"""Unit tests for the unified structured-output entry of LLMClient.

All tests run fully offline: the OpenAI client is replaced with fakes and
``chat_with_messages`` is monkeypatched, so no real network calls happen.
"""

from types import SimpleNamespace

import httpx
import pytest
from openai import APIError
from pydantic import BaseModel

from mr_data.config import settings
from mr_data.llm import LLMClient
from mr_data.llm.client import _extract_json

from conftest import capture_events, open_log_propagation


class _SimpleResult(BaseModel):
    value: int


def _make_client() -> LLMClient:
    return LLMClient(base_url="http://fake", api_key="fake", model="fake")


def _api_error(message: str) -> APIError:
    request = httpx.Request("POST", "http://fake/v1/chat/completions")
    return APIError(message, request=request, body=None)


class _FakeParseCompletions:
    """Fake ``beta.chat.completions`` endpoint with a call counter.

    贴近真实 SDK 行为：content 能被 response_format 校验时填 ``parsed`` 实例，
    否则 ``parsed=None``（JSON 非法/校验失败时 SDK 同样置 None）。"""

    def __init__(self, error: Exception | None = None, content: str = "{}"):
        self.error = error
        self.content = content
        self.parse_calls = 0

    def parse(self, **kwargs):
        self.parse_calls += 1
        if self.error is not None:
            raise self.error
        parsed = None
        try:
            parsed = kwargs["response_format"].model_validate_json(self.content)
        except Exception:
            pass
        message = SimpleNamespace(content=self.content, parsed=parsed)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class _FakeJsonObjectCompletions:
    """Fake ``chat.completions`` endpoint（json_object 中间档）。

    create 接收 response_format 参数（断言 ``{"type": "json_object"}`` 用），
    可注入异常或返回可控 content。"""

    def __init__(self, error: Exception | None = None, content: str = "{}"):
        self.error = error
        self.content = content
        self.create_calls = 0
        self.seen_response_formats: list = []

    def create(self, **kwargs):
        self.create_calls += 1
        self.seen_response_formats.append(kwargs.get("response_format"))
        if self.error is not None:
            raise self.error
        message = SimpleNamespace(content=self.content)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _inject_parse_api(client: LLMClient, completions: _FakeParseCompletions) -> None:
    client._client = SimpleNamespace(
        beta=SimpleNamespace(chat=SimpleNamespace(completions=completions))
    )


def _inject_api(
    client: LLMClient,
    parse_completions: _FakeParseCompletions,
    json_completions: _FakeJsonObjectCompletions | None = None,
) -> _FakeJsonObjectCompletions:
    """同时注入 beta（parse 档）与非 beta（json_object 档）两个 endpoint。"""
    if json_completions is None:
        json_completions = _FakeJsonObjectCompletions()
    client._client = SimpleNamespace(
        beta=SimpleNamespace(chat=SimpleNamespace(completions=parse_completions)),
        chat=SimpleNamespace(completions=json_completions),
    )
    return json_completions


# ---------------------------------------------------------------------------
# _extract_json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ('{"value": 1}', {"value": 1}),
    ('```json\n{"value": 2}\n```', {"value": 2}),
    ('好的，这是结果：\n{"value": 3}\n希望对你有帮助。', {"value": 3}),
])
def test_extract_json(text, expected):
    assert _extract_json(text) == expected


def test_extract_json_invalid_raises():
    with pytest.raises(ValueError):
        _extract_json("完全不是 JSON 的回复")


# ---------------------------------------------------------------------------
# llm_structured_mode = "prompt"
# ---------------------------------------------------------------------------


def test_prompt_mode_skips_parse(monkeypatch):
    monkeypatch.setattr(settings, "llm_structured_mode", "prompt")
    client = _make_client()
    completions = _FakeParseCompletions(content='{"value": 99}')
    _inject_parse_api(client, completions)

    captured = {}

    def fake_chat_with_messages(messages, temperature=0.7):
        captured["messages"] = messages
        return '```json\n{"value": 42}\n```'

    monkeypatch.setattr(client, "chat_with_messages", fake_chat_with_messages)

    result = client.structured_chat([{"role": "user", "content": "给个数字"}], _SimpleResult)

    assert result == {"value": 42}
    assert completions.parse_calls == 0
    # The JSON schema instruction must be injected as a leading system message.
    assert captured["messages"][0]["role"] == "system"
    assert "JSON Schema" in captured["messages"][0]["content"]


def test_prompt_mode_merges_into_existing_system_message(monkeypatch):
    monkeypatch.setattr(settings, "llm_structured_mode", "prompt")
    client = _make_client()

    captured = {}

    def fake_chat_with_messages(messages, temperature=0.7):
        captured["messages"] = messages
        return '{"value": 5}'

    monkeypatch.setattr(client, "chat_with_messages", fake_chat_with_messages)

    messages = [
        {"role": "system", "content": "你是助手。"},
        {"role": "user", "content": "给个数字"},
    ]
    result = client.structured_chat(messages, _SimpleResult)

    assert result == {"value": 5}
    assert len(captured["messages"]) == 2
    assert "你是助手。" in captured["messages"][0]["content"]
    assert "JSON Schema" in captured["messages"][0]["content"]


# ---------------------------------------------------------------------------
# llm_structured_mode = "json_object"
# ---------------------------------------------------------------------------


def test_json_object_mode_skips_parse_probe(monkeypatch):
    """钉死 json_object 档：直走 JSON 模式（跳过 parse 探测），response_format 正确。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "json_object")
    client = _make_client()
    parse_completions = _FakeParseCompletions(content='{"value": 99}')
    json_completions = _inject_api(
        client, parse_completions, _FakeJsonObjectCompletions(content='{"value": 7}')
    )

    result = client.structured_chat([{"role": "user", "content": "给个数字"}], _SimpleResult)

    assert result == {"value": 7}
    assert parse_completions.parse_calls == 0
    assert json_completions.create_calls == 1
    assert json_completions.seen_response_formats == [{"type": "json_object"}]


def test_json_object_mode_errors_propagate_no_fallback(monkeypatch):
    """钉死档语义与 parse/prompt 对称：失败直接抛错，不降级 prompt。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "json_object")
    client = _make_client()
    _inject_api(
        client,
        _FakeParseCompletions(),
        _FakeJsonObjectCompletions(error=_api_error("boom")),
    )

    with pytest.raises(APIError):
        client.structured_chat([{"role": "user", "content": "给个数字"}], _SimpleResult)


# ---------------------------------------------------------------------------
# llm_structured_mode = "auto"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("parse_error", [None, _api_error("parse not supported")],
                        ids=["success", "fallback"])
def test_auto_mode_parse_tier_and_in_round_fallback(monkeypatch, parse_error):
    """parse 成功直接消费 parsed；APIError 时本轮降级 json_object 并置 _parse_supported=False。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "auto")
    client = _make_client()
    completions = _FakeParseCompletions(
        error=parse_error, content='{"value": 11}' if parse_error is None else "{}"
    )
    json_completions = _inject_api(client, completions, _FakeJsonObjectCompletions(content='{"value": 7}'))

    monkeypatch.setattr(
        client, "chat_with_messages", lambda messages, temperature=0.7: '{"value": 7}'
    )

    assert client._parse_supported is True
    result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)
    if parse_error is None:
        assert result == {"value": 11}
        assert client._parse_supported is True
        assert json_completions.create_calls == 0
    else:
        assert result == {"value": 7}
        assert client._parse_supported is False
        # 本轮内不再重试 parse，直走 json_object。
        assert completions.parse_calls == 1
        assert json_completions.create_calls == 1

    if parse_error is not None:
        # 标记置 False 后同 client 后续调用跳过 parse（重置由 graph 层负责）。
        result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)
        assert result == {"value": 7}
        assert completions.parse_calls == 1
        assert json_completions.create_calls == 2
        # 模拟 graph.chat 每轮重探：重置后恢复 parse 档。
        client._parse_supported = True
        result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)
        assert result == {"value": 7}
        assert completions.parse_calls == 2


def test_auto_mode_three_tier_chain(monkeypatch, caplog):
    """parse 挂（APIError）→ json_object 挂（APIError）→ prompt 成；两次 fallback 事件各一。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "auto")
    client = _make_client()
    completions = _FakeParseCompletions(error=_api_error("no parse endpoint"))
    json_completions = _inject_api(
        client, completions, _FakeJsonObjectCompletions(error=_api_error("no json_object"))
    )
    open_log_propagation(caplog, monkeypatch, "mr_data.llm")

    monkeypatch.setattr(
        client, "chat_with_messages", lambda messages, temperature=0.7: '{"value": 7}'
    )

    result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)

    assert result == {"value": 7}
    assert completions.parse_calls == 1
    assert json_completions.create_calls == 1
    assert json_completions.seen_response_formats == [{"type": "json_object"}]
    assert len(capture_events(caplog, "llm.structured_parse_fallback")) == 1
    json_fallback = capture_events(caplog, "llm.structured_json_object_fallback")
    assert len(json_fallback) == 1
    assert json_fallback[0].details["response_format"] == "_SimpleResult"
    assert "no json_object" in json_fallback[0].details["error"]


def test_auto_mode_json_object_falls_to_prompt_on_invalid_json(monkeypatch, caplog):
    """json_object 档返回结构校验挂的 content（ValidationError 属 ValueError 子类）→ prompt 兜底。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "auto")
    client = _make_client()
    completions = _FakeParseCompletions(error=_api_error("no parse endpoint"))
    json_completions = _inject_api(
        client, completions, _FakeJsonObjectCompletions(content="完全不是 JSON")
    )
    open_log_propagation(caplog, monkeypatch, "mr_data.llm")

    monkeypatch.setattr(
        client, "chat_with_messages", lambda messages, temperature=0.7: '{"value": 9}'
    )

    result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)

    assert result == {"value": 9}
    assert json_completions.create_calls == 1
    assert len(capture_events(caplog, "llm.structured_json_object_fallback")) == 1


def test_auto_mode_json_object_falls_to_prompt_on_schema_validation_error(monkeypatch, caplog):
    """json_object 档返回合法 JSON 但 schema 校验失败（缺必填字段）→ prompt 兜底。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "auto")
    client = _make_client()
    completions = _FakeParseCompletions(error=_api_error("no parse endpoint"))
    json_completions = _inject_api(client, completions, _FakeJsonObjectCompletions(content="{}"))

    monkeypatch.setattr(
        client, "chat_with_messages", lambda messages, temperature=0.7: '{"value": 3}'
    )

    result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)

    assert result == {"value": 3}
    assert json_completions.create_calls == 1


def test_auto_mode_runtime_error_propagates_without_degrade(monkeypatch):
    """收窄捕获：parse 档 fake 抛 RuntimeError → 直接穿透、不降级、不置 _parse_supported。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "auto")
    client = _make_client()
    completions = _FakeParseCompletions(error=RuntimeError("parse not supported"))
    json_completions = _inject_api(client, completions, _FakeJsonObjectCompletions(content='{"value": 7}'))

    with pytest.raises(RuntimeError):
        client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)
    assert completions.parse_calls == 1
    assert json_completions.create_calls == 0
    assert client._parse_supported is True


def test_auto_mode_json_object_runtime_error_propagates(monkeypatch):
    """收窄捕获：json_object 档 RuntimeError 同样穿透，不再降级 prompt。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "auto")
    client = _make_client()
    completions = _FakeParseCompletions(error=_api_error("no parse endpoint"))
    _inject_api(client, completions, _FakeJsonObjectCompletions(error=RuntimeError("boom")))

    monkeypatch.setattr(
        client, "chat_with_messages", lambda messages, temperature=0.7: '{"value": 1}'
    )

    with pytest.raises(RuntimeError):
        client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)
    assert client._parse_supported is False  # parse 档 APIError 已降级，属本轮语义


def test_parse_main_path_uses_message_parsed(monkeypatch):
    """主路径消费 SDK 的 message.parsed，不再对 content 做 json.loads（改进 81）。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "parse")
    client = _make_client()
    # content 是非法 JSON：若走 json.loads 必然失败，结果正确即证明走了 .parsed。
    completions = _FakeParseCompletions(content="前面的解释……不是 JSON")
    _inject_parse_api(client, completions)
    # 强制 parsed 为合法实例，模拟 SDK 校验成功（真实 SDK 下两者同源）。
    original_parse = completions.parse

    def parse_with_parsed(**kwargs):
        resp = original_parse(**kwargs)
        resp.choices[0].message.parsed = _SimpleResult(value=21)
        return resp

    completions.parse = parse_with_parsed

    result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)

    assert result == {"value": 21}


def test_parse_falls_back_to_content_json_when_parsed_is_none(monkeypatch):
    """parsed=None（SDK 未填/校验失败）时兜底解析 content（改进 81 保留的兼容路径）。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "auto")
    client = _make_client()
    # "{}") 缺 value 必填字段 → model_validate_json 失败 → fake 置 parsed=None。
    completions = _FakeParseCompletions(content='{"value": 33}')

    def parse_no_parsed(**kwargs):
        completions.parse_calls += 1
        message = SimpleNamespace(content=completions.content, parsed=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    completions.parse = parse_no_parsed
    _inject_api(client, completions)

    result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)

    assert result == {"value": 33}
    assert completions.parse_calls == 1


def test_parse_fallback_strips_json_fence(monkeypatch):
    """parsed=None 且 content 带 ```json 围栏：回退走 _extract_json 解析成功（fix F-31）。"""
    monkeypatch.setattr(settings, "llm_structured_mode", "parse")
    client = _make_client()
    completions = _FakeParseCompletions(content='```json\n{"value": 55}\n```')

    def parse_no_parsed(**kwargs):
        completions.parse_calls += 1
        message = SimpleNamespace(content=completions.content, parsed=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    completions.parse = parse_no_parsed
    _inject_parse_api(client, completions)

    result = client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)

    assert result == {"value": 55}
    assert completions.parse_calls == 1


# ---------------------------------------------------------------------------
# llm_structured_mode = "parse"
# ---------------------------------------------------------------------------


def test_parse_mode_raises_on_error(monkeypatch):
    monkeypatch.setattr(settings, "llm_structured_mode", "parse")
    client = _make_client()
    completions = _FakeParseCompletions(error=RuntimeError("parse not supported"))
    _inject_parse_api(client, completions)

    monkeypatch.setattr(
        client, "chat_with_messages", lambda messages, temperature=0.7: '{"value": 1}'
    )

    with pytest.raises(RuntimeError):
        client.structured_chat([{"role": "user", "content": "x"}], _SimpleResult)
    # No fallback caching in parse mode.
    assert client._parse_supported is True
