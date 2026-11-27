"""web 记忆沉淀异步化测试（改进 112）。

graph._persist_web_memories：响应内批量 embed → 按 doc 生成任务闭包 →
background_runner（None = 同步内联，行为同改进前）。本文件锁：
runner 解耦、失败降级（embed/persist 均不阻断 turn）、批量幂等。
"""

import pytest

from mr_data.db import PostgresStore
from mr_data.models import WebDoc, WebDocMetadata
from mr_data.online import DialogueGraph

from conftest import capture_events, open_log_propagation

pytestmark = pytest.mark.usefixtures("reset_pg_state")


class FakeWebSearch:
    def __init__(self, docs):
        self._docs = docs

    def search(self, query):
        return self._docs


def _web_doc(
    content="太阳系有八大行星。",
    url="http://example.com/planets",
    extracted=True,
):
    return WebDoc(
        page_content=content,
        metadata=WebDocMetadata(url=url, title="行星", extracted=extracted),
    )


def _force_web_search(messages, response_format, temperature=0.2):
    user_prompt = messages[-1]["content"]
    return {
        "inner_monologue": "需要搜索",
        "personality_query": user_prompt,
        "memory_query": user_prompt,
        "needs_web_search": True,
        "search_query": user_prompt,
    }


def _build_graph(fake_llm, pg, chroma_store, monkeypatch, runner=None, docs=None):
    original_structured_chat = fake_llm.structured_chat

    def _patched_structured_chat(messages, response_format, temperature=0.2):
        if response_format.__name__ == "ThinkDecision":
            return _force_web_search(messages, response_format, temperature)
        return original_structured_chat(messages, response_format, temperature)

    monkeypatch.setattr(fake_llm, "structured_chat", _patched_structured_chat)
    return DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=fake_llm,
        web_search=FakeWebSearch(docs if docs is not None else [_web_doc()]),
        enable_web_search=True,
        background_runner=runner,
    )


def _planet_memories(chroma_store):
    docs = chroma_store.query_memories("八大行星", top_k=10)
    return [
        d for d in docs
        if "八大行星" in d.page_content and "[网络资料]" not in d.page_content
    ]


def test_web_memory_persist_deferred_to_runner(
    fake_llm, test_session_id, pg_available, chroma_store, monkeypatch
):
    """解耦：chat 返回时沉淀任务已提交但未执行；手动执行任务后落库。"""
    if not pg_available:
        pytest.skip("PostgreSQL not available")
    pg = PostgresStore()
    pg.create_session(test_session_id)

    captured = []
    graph = _build_graph(
        fake_llm, pg, chroma_store, monkeypatch, runner=captured.append
    )
    reply = graph.chat(test_session_id, "太阳系有几颗行星")
    assert reply.text

    # 关键断言：响应路径返回时，后台任务尚未执行。
    assert len(captured) == 1  # 单 doc 单任务
    assert chroma_store.memories.count() == 0

    captured[0]()  # 手动执行任务（= 队列 worker 所做的事）

    matched = _planet_memories(chroma_store)
    assert matched
    d = matched[0]
    assert d.metadata.source_type == "web"
    assert d.metadata.url == "http://example.com/planets"
    assert d.metadata.title == "行星"
    assert d.metadata.chunk_index == 0
    assert d.id.startswith("web:") and d.id.endswith(":c0")


def test_web_memory_persist_failure_does_not_abort_turn(
    fake_llm, test_session_id, pg_available, chroma_store, caplog, monkeypatch
):
    """persist 失败降级：写入抛错 → chat 正常返回 + 按 doc 隔离告警。"""
    if not pg_available:
        pytest.skip("PostgreSQL not available")
    pg = PostgresStore()
    pg.create_session(test_session_id)

    def _failing_add(*args, **kwargs):
        raise RuntimeError("模拟 Chroma 故障")

    monkeypatch.setattr(chroma_store, "add_memories_embedded", _failing_add)

    graph = _build_graph(fake_llm, pg, chroma_store, monkeypatch)  # runner=None 同步
    open_log_propagation(caplog, monkeypatch)  # 须在 graph 构造后（会重置 propagate）

    reply = graph.chat(test_session_id, "太阳系有几颗行星")
    assert reply.text
    assert chroma_store.memories.count() == 0

    records = capture_events(caplog, "chat.web_memory_write_failed")
    assert len(records) == 1
    assert records[0].session_id == test_session_id
    assert "模拟 Chroma 故障" in records[0].details["error"]


def test_web_memory_embed_failure_degrades_gracefully(
    fake_llm, test_session_id, pg_available, chroma_store, caplog, monkeypatch
):
    """embed 失败降级：批量嵌入抛错 → 跳过本轮沉淀 + 事件，chat 不受影响。"""
    if not pg_available:
        pytest.skip("PostgreSQL not available")
    pg = PostgresStore()
    pg.create_session(test_session_id)

    def _failing_embed(texts):
        raise RuntimeError("模拟 embedding 故障")

    monkeypatch.setattr(chroma_store, "embed_memory_texts", _failing_embed)

    graph = _build_graph(fake_llm, pg, chroma_store, monkeypatch)
    open_log_propagation(caplog, monkeypatch)

    reply = graph.chat(test_session_id, "太阳系有几颗行星")
    assert reply.text
    assert chroma_store.memories.count() == 0

    records = capture_events(caplog, "chat.web_memory_embed_failed")
    assert len(records) == 1
    assert "模拟 embedding 故障" in records[0].details["error"]


def test_web_memory_batch_idempotent_across_turns(
    fake_llm, test_session_id, pg_available, chroma_store, monkeypatch
):
    """批量写入幂等：同正文重抓 → 同 id 跳过，不翻倍。"""
    if not pg_available:
        pytest.skip("PostgreSQL not available")
    pg = PostgresStore()
    pg.create_session(test_session_id)

    graph = _build_graph(fake_llm, pg, chroma_store, monkeypatch)  # 同步兜底
    graph.chat(test_session_id, "太阳系有几颗行星")
    assert len(_planet_memories(chroma_store)) == 1

    graph.chat(test_session_id, "太阳系有几颗行星")
    assert len(_planet_memories(chroma_store)) == 1
