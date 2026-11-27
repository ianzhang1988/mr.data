from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from mr_data.cli import app
from mr_data.config import settings

from conftest import capture_events, open_log_propagation

runner = CliRunner()


class _FakeChatResult:
    def __init__(self, text: str = "ok", references: list | None = None):
        self.text = text
        self.blocks = []
        self._references = references or []

    @property
    def references(self):
        return self._references


def _sequential_prompt(inputs: list[str]):
    it = iter(inputs)

    def _prompt(*args, **kwargs):
        return next(it)

    return _prompt


class _FakeDialogueGraph:
    def __init__(self, **kwargs):
        # 坑 #6：假 graph 必须携带 pg/chroma/llm 属性，否则引擎回退构造
        # 真实 store（ChromaStore 加载 embedding 模型，分钟级开销）；pg 需有
        # dsn——OfflineScheduler 构造会读 engine.pg.dsn，缺了仍踩降级分支。
        self.pg = SimpleNamespace(dsn="fake-dsn")
        self.chroma = SimpleNamespace()
        self.llm = SimpleNamespace()

    def chat(self, session_id: str, user_input: str):
        return _FakeChatResult(f"reply-to-{user_input}")


class _FakePostgresStore:
    def __init__(self, **kwargs):
        pass

    def init_schema(self) -> None:
        pass

    def seed(self) -> None:
        pass

    def create_session(self, session_id: str | None = None) -> str:
        return session_id or "sess-1"

    def close_session(self, session_id: str) -> None:
        pass

    def list_active_sessions(self) -> list:
        return []

    def close_active_sessions(self, except_id: str | None = None) -> int:
        return 0

    def update_session_rating(self, session_id: str, score: int, comment: str | None) -> None:
        pass


def test_chat_turn_exception_continues_and_closes_session(monkeypatch):
    chat_calls = []
    fail_once = {"done": False}

    class FakeGraph(_FakeDialogueGraph):
        def chat(self, session_id: str, user_input: str):
            chat_calls.append(user_input)
            if not fail_once["done"]:
                fail_once["done"] = True
                raise RuntimeError("boom")
            return _FakeChatResult(f"reply-to-{user_input}")

    closed = []

    class FakePG(_FakePostgresStore):
        def close_session(self, session_id: str) -> None:
            closed.append(session_id)

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", FakeGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", FakePG)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["hi", "again", "/exit", ""]),
    )

    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 0
    assert chat_calls == ["hi", "again"]
    assert "本轮对话出错" in result.output
    assert closed == ["sess-1"]


def test_chat_empty_input_not_sent_to_graph(monkeypatch):
    """空回车/纯空白输入不进对话管线（真实 bug 回归：空串曾直达 graph.chat
    触发一次完整 LLM 轮）。"""
    chat_calls = []

    class FakeGraph(_FakeDialogueGraph):
        def chat(self, session_id: str, user_input: str):
            chat_calls.append(user_input)
            return _FakeChatResult(f"reply-to-{user_input}")

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", FakeGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", _FakePostgresStore)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["", "   ", "hi", "/exit", ""]),
    )

    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 0
    assert chat_calls == ["hi"]


def test_chat_loads_readline_when_available():
    """导入 mr_data.cli 后 readline 已加载（行编辑依赖：方向键、按字符删除；
    防 import 被误删导致静默退化）。CliRunner 非 TTY，这是可测的最强代理。"""
    import sys

    pytest.importorskip("readline")
    assert "readline" in sys.modules  # mr_data.cli 已在模块顶部 import 过


def test_chat_turn_exception_with_markup_escaped_and_loop_continues(monkeypatch):
    """改进 D.20：异常消息含 rich 标签时只 escape 插值，输出保留字面 '[red]'，
    主循环不因渲染异常被击穿（后续输入照常处理）。"""
    chat_calls = []

    class FakeGraph(_FakeDialogueGraph):
        def chat(self, session_id: str, user_input: str):
            chat_calls.append(user_input)
            raise RuntimeError("LLM 挂了 [red]")

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", FakeGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", _FakePostgresStore)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["hi", "/exit", ""]),
    )

    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 0
    assert "本轮对话出错" in result.output  # 标签骨架与纯文本断言不破
    assert "[red]" in result.output  # 字面标签保留（插值被 escape）
    assert chat_calls == ["hi"]  # 出错一轮后循环仍活到 /exit


def test_chat_show_references_rendering(monkeypatch):
    """改进 D.20：--show-references 渲染 references 摘要列表，
    不再 json.dumps 打印 blocks。

    改进 113：id 由 ` — {完整id}` 改为 ` · {截断id}`——kind:digest 形态截
    12 位（line:832a8c56c3d4），无冒号整体截 12 字符。"""
    refs = [
        SimpleNamespace(id="doc-1", source_type="web", summary="网页摘要"),
        SimpleNamespace(
            id="line:" + "a" * 64, source_type="line", summary="台词摘要"
        ),
    ]

    class FakeGraph(_FakeDialogueGraph):
        def chat(self, session_id: str, user_input: str):
            return _FakeChatResult(f"reply-to-{user_input}", references=refs)

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", FakeGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", _FakePostgresStore)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["hi", "/exit", ""]),
    )

    result = runner.invoke(app, ["chat", "--show-references"])

    assert result.exit_code == 0
    assert "[web] 网页摘要 · doc-1" in result.output
    assert f"[line] 台词摘要 · line:{'a' * 12}" in result.output
    assert '"references":' not in result.output  # json.dumps 痕迹已移除


def test_chat_rating_failure_still_closes_session(monkeypatch):
    closed = []

    class FakePG(_FakePostgresStore):
        def close_session(self, session_id: str) -> None:
            closed.append(session_id)

        def update_session_rating(self, session_id: str, score: int, comment: str | None) -> None:
            raise RuntimeError("db down")

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", _FakeDialogueGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", FakePG)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["hi", "/exit", "1", "nice"]),
    )

    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 0
    assert closed == ["sess-1"]


def test_chat_newsession_rating_failure_still_creates_session(
    monkeypatch, caplog, temp_log_dir
):
    """改进 97：/newsession 评分询问抛异常不穿出主循环——对话继续，
    旧会话已 close，新会话已创建；finally 再问评分同样兜住，事件
    cli.session_rating_failed 共记 2 次（/newsession 一次、finally 一次）。"""
    closed = []
    created = []

    class FakePG(_FakePostgresStore):
        def close_session(self, session_id: str) -> None:
            closed.append(session_id)

        def create_session(self, session_id: str | None = None) -> str:
            sid = session_id or f"sess-{len(created) + 1}"
            created.append(sid)
            return sid

    def _raise_rating(pg, session_id):
        raise RuntimeError("rating prompt broken")

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", _FakeDialogueGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", FakePG)
    monkeypatch.setattr("mr_data.cli._ask_session_rating", _raise_rating)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["/newsession", "hello-after", "/exit", ""]),
    )
    open_log_propagation(caplog, monkeypatch, "mr_data.cli")

    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 0
    assert closed == ["sess-1", "sess-2"]  # 旧会话照常关闭（finally 再关新会话）
    assert "New session: sess-2" in result.output  # 新会话照常创建
    assert "reply-to-hello-after" in result.output  # 对话继续处理后续输入
    assert len(capture_events(caplog, "cli.session_rating_failed")) == 2


def test_chat_startup_reuses_latest_active_and_closes_leftovers(monkeypatch):
    """改进 C.11：预置 2 个崩溃遗留 active → chat 启动续用最新一个（不建
    新会话），其余置 closed 进入归因候选；/exit 后 finally 正常关闭续用会话。"""
    actives = [
        SimpleNamespace(id="sess-new", status="active"),
        SimpleNamespace(id="sess-old", status="active"),
    ]
    closed_leftover = []
    closed = []
    created = []

    class FakePG(_FakePostgresStore):
        def list_active_sessions(self) -> list:
            return list(actives)

        def close_active_sessions(self, except_id: str | None = None) -> int:
            closed_leftover.append(except_id)
            return len([s for s in actives if s.id != except_id])

        def close_session(self, session_id: str) -> None:
            closed.append(session_id)

        def create_session(self, session_id: str | None = None) -> str:
            created.append(session_id)
            return "should-not-be-used"

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", _FakeDialogueGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", FakePG)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["/exit", ""]),
    )

    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 0
    assert closed_leftover == ["sess-new"]  # 清扫排除了续用会话
    assert created == []  # 续用绝不走 create_session
    assert "续用会话 sess-new" in result.output
    assert "1 个崩溃遗留会话已关闭" in result.output
    assert closed == ["sess-new"]  # finally 正常关闭续用会话


def test_chat_startup_creates_session_when_no_active(monkeypatch):
    """改进 C.11：无崩溃遗留 active → 正常 create_session 开新会话。"""
    created = []

    class FakePG(_FakePostgresStore):
        def create_session(self, session_id: str | None = None) -> str:
            created.append(session_id)
            return "sess-fresh"

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", _FakeDialogueGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", FakePG)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["/exit", ""]),
    )

    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 0
    assert created == [None]
    assert "Session: sess-fresh" in result.output


def test_chat_exit_cleanup_survives_scheduler_stop_failure(
    monkeypatch, caplog, temp_log_dir
):
    """改进 F-11：Runtime.stop() 抛异常不穿出 finally——记
    cli.scheduler_stop_failed 一次，评分询问与 close_session 仍执行。"""
    closed = []
    ratings = []

    class FakePG(_FakePostgresStore):
        def close_session(self, session_id: str) -> None:
            closed.append(session_id)

        def update_session_rating(self, session_id: str, score: int, comment: str | None) -> None:
            ratings.append((session_id, score, comment))

    def _raise_stop(self):
        raise RuntimeError("scheduler stuck")

    monkeypatch.setattr("mr_data.runtime.DialogueGraph", _FakeDialogueGraph)
    monkeypatch.setattr("mr_data.runtime.PostgresStore", FakePG)
    monkeypatch.setattr("mr_data.runtime.Runtime.stop", _raise_stop)
    monkeypatch.setattr(
        "mr_data.cli.Prompt.ask",
        _sequential_prompt(["hi", "/exit", "1", "nice"]),
    )
    open_log_propagation(caplog, monkeypatch, "mr_data.cli")

    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 0
    assert len(capture_events(caplog, "cli.scheduler_stop_failed")) == 1
    assert ratings == [("sess-1", 1, "nice")]  # 评分询问照常执行
    assert closed == ["sess-1"]  # close_session 照常执行


@pytest.mark.usefixtures("reset_pg_state")
def test_dimension_edit_oneshot_audit_includes_old(pg, caplog, monkeypatch):
    """改进 F-12：one-shot dimension_edit 审计 details 含 old（对齐交互模式）。"""
    dim_id = pg.insert_dimension("旧描述")
    open_log_propagation(caplog, monkeypatch, "mr_data.cli")

    result = runner.invoke(
        app, ["dimension", "edit", str(dim_id), "--description", "新描述", "--force"]
    )

    assert result.exit_code == 0
    recs = capture_events(caplog, "dimension_edit")
    assert len(recs) == 1
    assert recs[0].details["old"] == "旧描述"
    assert recs[0].details["new"] == "新描述"
    assert recs[0].details["dimension_id"] == dim_id


def test_serve_command_defaults_and_overrides(monkeypatch):
    """serve 子命令：默认取 settings，--host/--port 可覆盖；装配走 create_app。"""
    calls = {}

    class FakeApp:
        pass

    def fake_create_app(**kwargs):
        calls["create_app"] = kwargs
        return FakeApp()

    def fake_run(app, **kwargs):
        calls["run"] = {"app": app, **kwargs}

    monkeypatch.setattr("mr_data.server.main.create_app", fake_create_app)
    monkeypatch.setattr("mr_data.server.main.uvicorn.run", fake_run)

    result = runner.invoke(app, ["serve"])
    assert result.exit_code == 0
    assert calls["run"]["host"] == settings.server_host
    assert calls["run"]["port"] == settings.server_port

    result = runner.invoke(app, ["serve", "--host", "0.0.0.0", "--port", "9999"])
    assert result.exit_code == 0
    assert calls["run"]["host"] == "0.0.0.0"
    assert calls["run"]["port"] == 9999


def test_stop_runtime_with_notice_prints_when_slow(monkeypatch):
    """改进 112：drain 超 first_delay 后打印等待提示（含剩余任务数）。

    延迟参数注入小值，测试不阻塞真实 1s。
    """
    import time

    from mr_data.cli import _stop_runtime_with_notice

    printed: list[str] = []
    monkeypatch.setattr("mr_data.cli.rprint", lambda s: printed.append(s))

    class _FakeQueue:
        def pending(self):
            return 3

    class _FakeRuntime:
        task_queue = _FakeQueue()

        def stop(self):
            time.sleep(0.05)

    _stop_runtime_with_notice(_FakeRuntime(), first_delay=0.01, repeat_delay=0.02)
    # 行为断言（guidelines 2.1：提示语文案是易变面，不逐字锁）：
    # 提示确实发生（printed 非空）且剩余任务数透传正确。
    assert printed
    assert any("3" in s for s in printed)


def test_stop_runtime_with_notice_silent_when_fast(monkeypatch):
    """快速退出（drain 在 first_delay 内完成）→ 零打印噪音。"""
    from mr_data.cli import _stop_runtime_with_notice

    printed: list[str] = []
    monkeypatch.setattr("mr_data.cli.rprint", lambda s: printed.append(s))

    class _FakeRuntime:
        task_queue = None

        def stop(self):
            return None

    _stop_runtime_with_notice(_FakeRuntime(), first_delay=0.01, repeat_delay=0.02)
    assert printed == []


def test_init_env_generates_example_and_never_touches_env(tmp_path, monkeypatch):
    """init-env 生成 .env.example（内容 = 程序模板渲染），且绝不触碰已有 .env。"""
    from mr_data.env_template import render_env

    monkeypatch.setattr("mr_data.cli._PROJECT_ROOT", tmp_path)
    (tmp_path / ".env").write_text("REAL_KEY=sk-keep-me\n", encoding="utf-8")

    result = runner.invoke(app, ["init-env"])

    assert result.exit_code == 0
    assert (tmp_path / ".env.example").read_text(encoding="utf-8") == render_env()
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "REAL_KEY=sk-keep-me\n"


def test_init_env_refreshes_stale_example(tmp_path, monkeypatch):
    """.env.example 是生成物：重复执行覆盖刷新为当前程序模板（不追加、不残留旧内容）。"""
    from mr_data.env_template import render_env

    monkeypatch.setattr("mr_data.cli._PROJECT_ROOT", tmp_path)
    (tmp_path / ".env.example").write_text("STALE=1\n", encoding="utf-8")

    result = runner.invoke(app, ["init-env"])

    assert result.exit_code == 0
    assert (tmp_path / ".env.example").read_text(encoding="utf-8") == render_env()
