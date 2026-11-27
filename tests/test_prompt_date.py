"""当前日期注入：think 与回复生成两处 prompt 均含当日日期锚点。"""

from datetime import datetime

import pytest

from mr_data.online import DialogueGraph

from conftest import FakeLLMClient


class _CaptureThinkLLM(FakeLLMClient):
    """捕获 ThinkDecision 的 structured_chat messages。"""

    def __init__(self):
        super().__init__()
        self.think_messages = None

    def structured_chat(self, messages, response_format, temperature=0.2):
        if response_format.__name__ == "ThinkDecision":
            self.think_messages = messages
        return super().structured_chat(messages, response_format, temperature)


class _CaptureReplyLLM(FakeLLMClient):
    """捕获 AssistantReply 的 structured_chat messages。"""

    def __init__(self):
        super().__init__()
        self.reply_messages = None

    def structured_chat(self, messages, response_format, temperature=0.2):
        if response_format.__name__ == "AssistantReply":
            self.reply_messages = messages
        return super().structured_chat(messages, response_format, temperature)


def test_think_prompt_contains_current_date(chroma_store):
    """think 的 system prompt 含当日日期，search_query 年份不再依赖知识截止。"""
    llm = _CaptureThinkLLM()
    graph = DialogueGraph(
        pg_store=object(),
        chroma_store=chroma_store,
        llm=llm,
        enable_web_search=False,
    )
    state = {
        "session_id": "test-session",
        "user_input": "测试输入",
        "dimensions": [],
        "selected_dimension_ids": [],
        "messages": [],
    }

    graph._think(state)

    today = datetime.now().date().isoformat()
    assert llm.think_messages is not None
    assert today in llm.think_messages[0]["content"]


@pytest.mark.usefixtures("reset_pg_state")
def test_assemble_prompt_contains_current_date(
    test_session_id, pg, chroma_store
):
    """回复生成的 guidance 段含当日日期，相对时间词有锚点。"""
    pg.create_session(test_session_id)

    llm = _CaptureReplyLLM()
    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=llm,
        enable_web_search=False,
    )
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

    graph._assemble_and_generate(state)

    today = datetime.now().date().isoformat()
    assert llm.reply_messages is not None
    assert today in llm.reply_messages[0]["content"]
