"""embedding 输入超字符预算防御日志测试（改进 113）。

embedding_max_tokens×4 为字符启发式阈值；超长记 chroma.embedding_input_over_budget
warning（含 entry/char_count/threshold），不阻断写入/查询。当前语料 max 389
token 零触发，纯防御遥测。
"""

import pytest

from mr_data.config import settings
from mr_data.models import PersonalityEvent

from conftest import capture_events, open_log_propagation

_EVENT = "chroma.embedding_input_over_budget"


@pytest.fixture
def over_budget_text():
    return "长" * (settings.embedding_max_tokens * 4 + 1)


def test_add_personality_event_over_budget_warns_but_writes(
    chroma_store, caplog, monkeypatch, over_budget_text
):
    open_log_propagation(caplog, monkeypatch, logger_name="mr_data.chroma")
    event = PersonalityEvent(
        content="短台词",
        context=over_budget_text,
        dimension_ids=[1],
        source_type="line",
    )
    doc_id = chroma_store.add_personality_event(event)

    records = capture_events(caplog, _EVENT)
    assert len(records) == 1
    details = records[0].details
    assert details["entry"] == "add_personality_event"
    assert details["char_count"] == len(over_budget_text)
    assert details["threshold"] == settings.embedding_max_tokens * 4
    # 防御不阻断：文档照常落库
    assert chroma_store.personality.get(ids=[doc_id])["ids"] == [doc_id]


def test_query_memories_over_budget_warns(
    chroma_store, caplog, monkeypatch, over_budget_text
):
    open_log_propagation(caplog, monkeypatch, logger_name="mr_data.chroma")
    chroma_store.add_memory("s1", "短记忆")

    caplog.clear()
    chroma_store.query_memories(over_budget_text)

    records = capture_events(caplog, _EVENT)
    assert len(records) == 1
    assert records[0].details["entry"] == "query_memories"


def test_short_text_never_warns(chroma_store, caplog, monkeypatch):
    open_log_propagation(caplog, monkeypatch, logger_name="mr_data.chroma")
    chroma_store.add_memory("s1", "短记忆")
    chroma_store.query_memories("短查询")

    assert capture_events(caplog, _EVENT) == []
