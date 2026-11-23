import uuid

import pytest

from mr_data.llm import LLMClient
from mr_data.online import DialogueGraph

pytestmark = pytest.mark.usefixtures("reset_pg_state")


class RecordingFakeLLM(LLMClient):
    """Fake LLM that records the last system prompt."""

    def __init__(self):
        super().__init__(base_url="http://fake", api_key="fake", model="fake")
        self.last_system: str = ""
        self.last_prompt: str = ""

    def _record_messages(self, messages: list[dict]) -> None:
        system_parts = [m.get("content", "") for m in messages if m.get("role") == "system"]
        user_parts = [m.get("content", "") for m in messages if m.get("role") == "user"]
        self.last_system = "\n\n".join(system_parts)
        self.last_prompt = "\n\n".join(user_parts)

    def chat(self, system_prompt: str, user_prompt: str, temperature: float = 0.7) -> str:
        self.last_system = system_prompt
        self.last_prompt = user_prompt
        if "性格维度选择助手" in system_prompt:
            return '{"dimension_ids": [1]}'
        if "检索查询" in system_prompt and "内心独白" in system_prompt:
            return "检索查询：用户查询改写 内心独白：这是一个测试内心独白"
        return "这是一个测试回复。"

    def chat_with_messages(self, messages: list[dict], temperature: float = 0.7) -> str:
        self._record_messages(messages)
        return "这是一个测试回复。"

    def structured_chat(self, messages: list[dict], response_format, temperature=0.2):
        self._record_messages(messages)
        name = response_format.__name__
        if name == "AssistantReply":
            return {
                "text": "这是一个测试回复。",
                "blocks": [
                    {"text": "这是一个测试回复。", "references": []}
                ],
            }
        return {"deltas": []}


@pytest.fixture
def recording_fake_llm():
    return RecordingFakeLLM()


def test_seed_user_identities(pg):

    identities = pg.list_user_identities()
    assert len(identities) >= 2

    picard = next((i for i in identities if i.name == "Picard"), None)
    assert picard is not None
    assert picard.is_default is True
    assert picard.is_protected is True
    assert "舰长" in picard.description
    assert "Enterprise-D" in picard.description
    assert "Earl Grey" in picard.description

    normal = next((i for i in identities if i.name == "User"), None)
    assert normal is not None
    assert normal.is_protected is True
    assert normal.is_default is False


def test_protected_identity_cannot_be_deleted(pg):

    with pytest.raises(ValueError):
        pg.delete_user_identity("Picard")


def test_default_identity_delete_falls_back_to_protected(pg):
    """T-14：默认身份（非 protected）删除后，回落到受保护身份
    （postgres.py get_current_user_identity / delete_user_identity 回退逻辑）。"""
    identity_id = pg.insert_user_identity(
        name=f"temp-default-{uuid.uuid4().hex[:8]}",
        role="临时",
        description="临时默认身份",
        is_default=False,
        is_protected=False,
    )
    assert pg.set_default_user_identity(str(identity_id)) is True
    current = pg.get_current_user_identity()
    assert current is not None and current.id == identity_id

    assert pg.delete_user_identity(str(identity_id)) is True

    fallback = pg.get_current_user_identity()
    assert fallback is not None
    assert fallback.is_protected is True  # 回退到受保护身份（Picard）
    assert fallback.id != identity_id


def test_protected_identity_rename_rejected_at_store(pg):
    """X-3（改进 111）：protected 守卫下沉 store 层——改名/改 role 抛 ValueError；
    description-only 编辑仍合法（精确镜像 CLI pre-check 语义）。"""
    with pytest.raises(ValueError):
        pg.update_user_identity("Picard", name="Renamed")
    with pytest.raises(ValueError):
        pg.update_user_identity("Picard", role="新角色")

    # description-only：合法路径，锁死「不能 blanket 拒绝」
    assert pg.update_user_identity("Picard", description="updated desc")
    picard = pg.get_user_identity("Picard")
    assert picard is not None
    assert picard.description == "updated desc"
    assert picard.name == "Picard"


def test_protected_identity_rename_rejected_at_cli(pg, pg_available):
    """T-14/X-3：protected 身份改名/改角色在 CLI 层被拒（pre-check 友好提示）；
    store 层守卫（改进 111）为 server/未来调用方的防御纵深，语义一致。"""
    if not pg_available:
        pytest.skip("PostgreSQL not available")

    from typer.testing import CliRunner

    from mr_data.cli import identity_app

    runner = CliRunner()
    result = runner.invoke(identity_app, ["edit", "Picard", "--name", "Renamed"])
    assert result.exit_code == 1
    assert "Protected identities can only have description edited" in result.output
    # 拒绝后 protected 身份原样保留
    assert pg.get_user_identity("Picard") is not None


def test_numeric_name_resolves_as_id_first(pg):
    """T-14：纯数字命名的二义边界——_resolve_user_identity 显式按 isdigit
    走 id 优先解析：名为 "123" 的身份无法按名字命中（无 id=123 时返回 None），
    锁定实现现有的 id 优先消歧语义。"""
    pg.insert_user_identity(
        name="123",
        role="数字命名",
        description="纯数字名字",
        is_default=False,
        is_protected=False,
    )

    # id 优先："123" 被当作 id 查询，查不到即返回 None——名字形同虚设
    assert pg.get_user_identity("123") is None
    # 按真实 id 字符串解析仍正常工作
    picard = pg.get_user_identity("Picard")
    assert picard is not None
    assert pg.get_user_identity(str(picard.id)).name == "Picard"


def test_user_identity_crud(pg):

    unique_name = f"test-user-{uuid.uuid4().hex[:8]}"
    identity_id = pg.insert_user_identity(
        name=unique_name,
        role="测试角色",
        description="测试身份说明",
        is_default=False,
        is_protected=False,
    )
    assert identity_id > 0

    identity = pg.get_user_identity(unique_name)
    assert identity is not None
    assert identity.name == unique_name
    assert identity.role == "测试角色"

    assert pg.update_user_identity(unique_name, role="更新角色")
    updated = pg.get_user_identity(str(identity_id))
    assert updated is not None
    assert updated.role == "更新角色"

    assert pg.set_default_user_identity(str(identity_id)) is True
    current = pg.get_current_user_identity()
    assert current is not None
    assert current.id == identity_id

    assert pg.delete_user_identity(str(identity_id)) is True
    assert pg.get_user_identity(str(identity_id)) is None


def test_user_identity_in_system_prompt(
    pg, chroma_store, recording_fake_llm, test_session_id
):
    pg.set_default_user_identity("Picard")
    pg.create_session(test_session_id)

    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=recording_fake_llm,
        enable_web_search=False,
    )
    reply = graph.chat(test_session_id, "你好")
    assert reply.text

    system = recording_fake_llm.last_system
    assert "Picard" in system
    assert "舰长" in system
    assert "Enterprise-D" in system


def test_chat_help_output(pg, capsys):

    from mr_data.cli import _print_chat_help

    _print_chat_help(pg)
    captured = capsys.readouterr()
    output = captured.out
    assert "/help" in output
    assert "/newsession" in output
    assert "/exit" in output
    assert "/quit" in output
    assert "/bye" in output
    assert "identity list" in output
    assert "当前用户身份" in output


def test_chat_help_escapes_identity_markup(pg, capsys):
    """改进 D.20：身份名含 rich 标签时帮助信息输出字面标签，不炸不串样式。"""
    from mr_data.cli import _print_chat_help

    pg.insert_user_identity(
        name="Hacker[red]",
        role="测试",
        description="desc",
        is_default=True,
    )
    _print_chat_help(pg)
    output = capsys.readouterr().out
    assert "Hacker[red]" in output
