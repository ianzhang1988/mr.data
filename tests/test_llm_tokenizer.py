"""tokenizer 降级链（T-7）：tiktoken 不可用/构造抛异常时回退字符启发式
（len // 4 + 1），并发射一次 llm.tokenize_fallback 事件。
"""

import sys
from types import ModuleType

import pytest

from conftest import capture_events, open_log_propagation

from mr_data.llm.tokenizer import TokenCounter


@pytest.fixture
def broken_tiktoken(monkeypatch):
    """注入 tiktoken.get_encoding 构造抛异常的假模块，模拟 tiktoken 损坏。"""
    fake = ModuleType("tiktoken")

    def _get_encoding(name):
        raise ValueError(f"unsupported encoding: {name}")

    fake.get_encoding = _get_encoding
    monkeypatch.setitem(sys.modules, "tiktoken", fake)


def test_count_falls_back_to_heuristic_on_tiktoken_failure(broken_tiktoken):
    counter = TokenCounter(model="cl100k_base")
    text = "a" * 100
    assert counter.count(text) == 100 // 4 + 1
    # 空文本短路，不触发降级路径
    assert counter.count("") == 0
    # 失败时未建立编码缓存，重复调用仍走启发式且结果稳定
    assert counter.count("abcd") == 2
    assert counter.count(text) == 100 // 4 + 1


def test_tokenize_fallback_event_emitted_once(broken_tiktoken, caplog, monkeypatch):
    open_log_propagation(caplog, monkeypatch, logger_name="mr_data.llm")
    counter = TokenCounter(model="cl100k_base")

    counter.count("hello world")
    counter.count("again")  # 第二次调用不重复告警（_fallback_warned 只记一次）

    events = capture_events(caplog, "llm.tokenize_fallback")
    assert len(events) == 1
    details = events[0].details
    assert details["model"] == "cl100k_base"
    assert details["text_len"] == len("hello world")
    assert details["error_type"] == "ValueError"
    assert "unsupported encoding" in details["error"]
