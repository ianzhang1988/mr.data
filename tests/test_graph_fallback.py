"""Fallback and hardening tests for the online dialogue chain."""

import pytest

from mr_data.models import (
    PersonalityDocMetadata,
    ReplyBlock,
    WebDoc,
    WebDocMetadata,
)
from mr_data.online import DialogueGraph

from conftest import FakeLLMClient, capture_events, open_log_propagation


class _BothRepliesFailLLM(FakeLLMClient):
    """structured_chat（AssistantReply）与 chat_with_messages 都抛异常。"""

    def structured_chat(self, messages, response_format, temperature=0.2):
        if response_format.__name__ == "AssistantReply":
            raise RuntimeError("structured reply failed")
        return super().structured_chat(messages, response_format, temperature)

    def chat_with_messages(self, messages, temperature=0.7):
        raise RuntimeError("plain fallback failed")


class _StructuredReplyFailsLLM(FakeLLMClient):
    """structured_chat（AssistantReply）抛异常；纯文本 chat_with_messages 仍成功。"""

    def structured_chat(self, messages, response_format, temperature=0.2):
        if response_format.__name__ == "AssistantReply":
            raise RuntimeError("structured reply failed")
        return super().structured_chat(messages, response_format, temperature)


@pytest.mark.usefixtures("reset_pg_state")
def test_assemble_and_log_static_fallback(
    test_session_id, pg, chroma_store, temp_log_dir
):
    """结构化与纯文本回复都失败时，assemble 返回静态兜底且 log_dialogue 仍落库。

    直接调用两个节点而非完整的 graph.chat：end-to-end 在 pgembed 冷启动时
    偶发出现新连接看不到刚提交 session 的时序问题，而节点级调用能稳定复现
    相同的降级与落库语义。
    """
    pg.create_session(test_session_id)

    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=_BothRepliesFailLLM(),
        enable_web_search=False,
    )

    dimensions = pg.list_dimensions(active_only=True)
    identity = pg.get_identity()
    state = {
        "session_id": test_session_id,
        "user_input": "测试输入",
        "identity": identity,
        "user_identity": None,
        "dimensions": dimensions,
        "selected_dimension_ids": [d.id for d in dimensions if d.id is not None],
        "personality_docs": [],
        "memory_docs": [],
        "messages": [],
        "web_docs": [],
        "inner_monologue": None,
    }

    # 安全关键例外（testing-guidelines §2.1）：兜底文案是面向用户的
    # 产品行为（LLM 全链路失败时的用户可见回复），必须逐字锁定，
    # 不因「文案不是契约」原则松绑（H-4 判定保留）。
    expected_text = "我的处理回路暂时受到干扰，无法组织回复。"
    assemble_state = graph._assemble_and_generate(state)

    assert assemble_state["reply"] == expected_text
    assert assemble_state["reply_blocks"] == [ReplyBlock(text=expected_text, references=[])]

    graph._log_dialogue(assemble_state)

    # 当轮对话仍应写入 Postgres：user + assistant 各一条。
    with pg._cursor() as cur:
        cur.execute(
            "SELECT role, content FROM dialogue_logs WHERE session_id = %s ORDER BY id",
            (test_session_id,),
        )
        rows = cur.fetchall()

    assert len(rows) == 2
    assert rows[0]["role"] == "user"
    assert rows[0]["content"] == "测试输入"
    assert rows[1]["role"] == "assistant"
    # 同上：兜底文案与 DB 落库内容逐字绑定系安全关键例外（H-4）。
    assert rows[1]["content"] == expected_text


@pytest.mark.usefixtures("reset_pg_state")
def test_assemble_falls_back_to_plain_text_reply(
    test_session_id, pg, chroma_store, caplog, monkeypatch
):
    """中间层降级：结构化回复失败 → 纯文本 chat_with_messages 成功。

    断言 chat.reply_fallback 恰好 1 条且无 chat.reply_fallback_failed。
    """
    pg.create_session(test_session_id)

    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=_StructuredReplyFailsLLM(),
        enable_web_search=False,
    )
    open_log_propagation(caplog, monkeypatch)  # 须在 graph 构造后（构造会重置 propagate）

    dimensions = pg.list_dimensions(active_only=True)
    state = {
        "session_id": test_session_id,
        "user_input": "测试输入",
        "identity": pg.get_identity(),
        "user_identity": None,
        "dimensions": dimensions,
        "selected_dimension_ids": [d.id for d in dimensions if d.id is not None],
        "personality_docs": [],
        "memory_docs": [],
        "messages": [],
        "web_docs": [],
        "inner_monologue": None,
    }

    assemble_state = graph._assemble_and_generate(state)

    expected_text = "这是一个测试回复。"
    assert assemble_state["reply"] == expected_text
    assert assemble_state["reply_blocks"] == [ReplyBlock(text=expected_text, references=[])]

    assert len(capture_events(caplog, "chat.reply_fallback")) == 1
    assert capture_events(caplog, "chat.reply_fallback_failed") == []


def test_retrieve_personality_failure_returns_empty_docs(
    fake_llm, chroma_store, monkeypatch
):
    graph = DialogueGraph(
        pg_store=None,
        chroma_store=chroma_store,
        llm=fake_llm,
        enable_web_search=False,
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("chroma personality query failed")

    monkeypatch.setattr(chroma_store, "query_personality", _boom)

    state = {
        "session_id": "test-session",
        "user_input": "测试输入",
        "personality_query": "测试性格查询",
        "retrieval_query": "测试记忆查询",
    }
    result = graph._retrieve_personality(state)

    assert result["personality_docs"] == []


@pytest.mark.parametrize(
    "dim_ids_str, expected_ids",
    [
        ("1,abc,3", [1, 3]),
        ("", []),
        (None, []),
        (" 2 , bad , 4 ", [2, 4]),
        ("abc", []),
        ("1,2,3", [1, 2, 3]),
    ],
)
def test_from_chroma_metadata_tolerates_dirty_dimension_ids(
    dim_ids_str, expected_ids
):
    meta = {
        "utterance": "test",
        "source_id": "src-1",
        "dimension_ids": dim_ids_str,
    }
    parsed = PersonalityDocMetadata.from_chroma_metadata(meta)
    assert parsed.dimension_ids == expected_ids
    assert parsed.utterance == "test"
    assert parsed.source_id == "src-1"


@pytest.mark.usefixtures("reset_pg_state")
def test_log_dialogue_web_memory_query_falls_back_to_user_input(
    test_session_id, pg, chroma_store
):
    """F-22：think 产空 retrieval_query 时，落库的 web 记忆 metadata.query
    回退为用户输入（与检索节点的 or 回退语义一致，不回退为空串）。"""
    pg.create_session(test_session_id)

    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=FakeLLMClient(),
        enable_web_search=False,
    )

    dimensions = pg.list_dimensions(active_only=True)
    state = {
        "session_id": test_session_id,
        "user_input": "用户原始输入",
        "retrieval_query": "",
        "identity": pg.get_identity(),
        "user_identity": None,
        "dimensions": dimensions,
        "selected_dimension_ids": [d.id for d in dimensions if d.id is not None],
        "personality_docs": [],
        "memory_docs": [],
        "messages": [],
        "web_docs": [
            WebDoc(
                page_content="网络资料正文",
                metadata=WebDocMetadata(
                    url="https://example.com", title="标题", extracted=True
                ),  # D-5 沉淀闸：模拟已抽取全文文档
            )
        ],
        "inner_monologue": None,
        "reply": "这是一个测试回复。",
        "reply_blocks": [ReplyBlock(text="这是一个测试回复。", references=[])],
    }

    graph._log_dialogue(state)

    stored = chroma_store.memories.get(include=["metadatas"])
    assert len(stored["metadatas"]) >= 1
    assert all(meta["query"] == "用户原始输入" for meta in stored["metadatas"])


@pytest.mark.usefixtures("reset_pg_state")
def test_log_dialogue_web_memory_query_records_search_query(
    test_session_id, pg, chroma_store
):
    """F-22 扩充：metadata.query 记实际发给搜索引擎的取词（search_query 口径），

    与 _retrieve_web 的取值链（search_query → retrieval_query → user_input）对齐，
    而非记忆库语义查询 retrieval_query。"""
    pg.create_session(test_session_id)

    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=FakeLLMClient(),
        enable_web_search=False,
    )

    dimensions = pg.list_dimensions(active_only=True)
    state = {
        "session_id": test_session_id,
        "user_input": "用户原始输入",
        "retrieval_query": "记忆库语义查询",
        "search_query": "实际搜索词",
        "identity": pg.get_identity(),
        "user_identity": None,
        "dimensions": dimensions,
        "selected_dimension_ids": [d.id for d in dimensions if d.id is not None],
        "personality_docs": [],
        "memory_docs": [],
        "messages": [],
        "web_docs": [
            WebDoc(
                page_content="网络资料正文",
                metadata=WebDocMetadata(
                    url="https://example.com", title="标题", extracted=True
                ),  # D-5 沉淀闸：模拟已抽取全文文档
            )
        ],
        "inner_monologue": None,
        "reply": "这是一个测试回复。",
        "reply_blocks": [ReplyBlock(text="这是一个测试回复。", references=[])],
    }

    graph._log_dialogue(state)

    stored = chroma_store.memories.get(include=["metadatas"])
    assert len(stored["metadatas"]) >= 1
    assert all(meta["query"] == "实际搜索词" for meta in stored["metadatas"])


class _StructuredReplyFailsOnceLLM(FakeLLMClient):
    """structured_chat（AssistantReply）第一次抛异常，第二次成功。"""

    def __init__(self):
        super().__init__()
        self.assistant_reply_calls = 0
        self.plain_text_calls = 0

    def structured_chat(self, messages, response_format, temperature=0.2):
        if response_format.__name__ == "AssistantReply":
            self.assistant_reply_calls += 1
            if self.assistant_reply_calls == 1:
                raise RuntimeError("transient blank reply")
        return super().structured_chat(messages, response_format, temperature)

    def chat_with_messages(self, messages, temperature=0.7):
        self.plain_text_calls += 1
        return super().chat_with_messages(messages, temperature)


class _StructuredFailsPlainReturnsJsonLLM(FakeLLMClient):
    """structured_chat（AssistantReply）始终抛异常；纯文本兜底返回 AssistantReply JSON。"""

    def structured_chat(self, messages, response_format, temperature=0.2):
        if response_format.__name__ == "AssistantReply":
            raise RuntimeError("structured reply failed")
        return super().structured_chat(messages, response_format, temperature)

    def chat_with_messages(self, messages, temperature=0.7):
        return (
            '{"text": "重解析回复。", "blocks": [{"text": "重解析回复。", '
            '"references": [{"id": "unknown-id", "source_type": "web", '
            '"summary": "不存在的素材"}]}]}'
        )


def _assemble_state(pg, test_session_id):
    dimensions = pg.list_dimensions(active_only=True)
    return {
        "session_id": test_session_id,
        "user_input": "测试输入",
        "identity": pg.get_identity(),
        "user_identity": None,
        "dimensions": dimensions,
        "selected_dimension_ids": [d.id for d in dimensions if d.id is not None],
        "personality_docs": [],
        "memory_docs": [],
        "messages": [],
        "web_docs": [],
        "inner_monologue": None,
    }


@pytest.mark.usefixtures("reset_pg_state")
def test_structured_reply_retried_once_before_fallback(
    test_session_id, pg, chroma_store
):
    """结构化回复首次失败（如空白响应）先原样重试一次，成功则不降级纯文本。"""
    pg.create_session(test_session_id)

    llm = _StructuredReplyFailsOnceLLM()
    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=llm,
        enable_web_search=False,
    )

    assemble_state = graph._assemble_and_generate(_assemble_state(pg, test_session_id))

    assert llm.assistant_reply_calls == 2
    assert llm.plain_text_calls == 0
    assert assemble_state["reply"] == "这是一个测试回复。"


@pytest.mark.usefixtures("reset_pg_state")
def test_plain_text_fallback_reparsed_as_structured(
    test_session_id, pg, chroma_store, caplog, monkeypatch
):
    """纯文本兜底输出若实为 AssistantReply JSON，按结构化结果使用并过滤未知引用，
    避免原始 JSON 直接泄漏给用户（session b5f407aa #40 的泄漏形态）。"""
    pg.create_session(test_session_id)

    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=_StructuredFailsPlainReturnsJsonLLM(),
        enable_web_search=False,
    )
    open_log_propagation(caplog, monkeypatch)  # 须在 graph 构造后（构造会重置 propagate）

    assemble_state = graph._assemble_and_generate(_assemble_state(pg, test_session_id))

    assert assemble_state["reply"] == "重解析回复。"
    # unknown-id 不在 known_refs 中，引用被过滤为空。
    assert assemble_state["reply_blocks"] == [
        ReplyBlock(text="重解析回复。", references=[])
    ]
    assert len(capture_events(caplog, "chat.reply_fallback_reparsed")) == 1
