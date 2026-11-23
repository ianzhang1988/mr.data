"""改进 75：离线归因 prompt 的 transcript token 预算保护。

覆盖：
- 短会话：prompt 无省略标记，system 保留「完整会话记录」原文（热路径零变化）；
- 超长会话：prompt 含省略标记且 N 与实际省略行数一致，首尾行保留且 [#id] 完整，
  system / prompt 措辞替换为省略版；
- 退化：llm_context_token_limit 极小不抛异常，至少第一行仍在 prompt 中。

fake pg / fake llm 均为 MagicMock 风格（参考 tests/test_attribution_empty_sessions.py）。
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
import re

import pytest

from mr_data.config import settings
from mr_data.models import DialogueLog
from mr_data.offline.attribution import AttributionEngine, AttributionResult

_BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)

# 省略标记的识别锚点，与 src attribution.py 自行定位标记的口径一致
# （"中间省略" in line，attribution.py:450）。只锚最小稳定子串，
# 不逐字锁整条标记文案（H-2）。
OMITTED_ANCHOR = "中间省略"
# transcript 行结构：{role}[#{id}]: ...
_TRANSCRIPT_LINE_RE = re.compile(r"^(?:user|assistant|system)\[#\d+\]")
_ID_RE = re.compile(r"\[#(\d+)\]")


def _make_engine(captured: dict) -> AttributionEngine:
    pg = MagicMock()
    pg.get_identity.return_value = None
    pg.list_dimensions.return_value = []
    pg.list_session_dimension_ids.return_value = []
    pg.get_session.return_value = None

    llm = MagicMock()

    def _chat_structured(system, prompt, response_format, temperature=0.2):
        captured["system"] = system
        captured["prompt"] = prompt
        return {"deltas": []}

    llm.chat_structured.side_effect = _chat_structured
    return AttributionEngine(pg_store=pg, chroma_store=MagicMock(), llm=llm)


def _make_logs(session_id: str, contents: list[tuple[str, str]]) -> list[DialogueLog]:
    """contents: (role, content) 列表，id 从 1 递增。"""
    return [
        DialogueLog(
            id=i + 1,
            session_id=session_id,
            role=role,
            content=content,
            created_at=_BASE_TIME + timedelta(seconds=i),
        )
        for i, (role, content) in enumerate(contents)
    ]


def test_short_session_prompt_has_no_omission_marker():
    captured: dict = {}
    engine = _make_engine(captured)
    logs = _make_logs("s-short", [("user", "你好"), ("assistant", "你好！有什么可以帮你？")])

    result = engine._attribute_session("s-short", logs)

    assert isinstance(result, AttributionResult)
    assert result.deltas == []
    assert OMITTED_ANCHOR not in captured["prompt"]
    assert "完整会话记录" in captured["system"]
    assert "user[#1]" in captured["prompt"]
    assert "assistant[#2]" in captured["prompt"]


def test_long_session_transcript_is_head_tail_truncated():
    captured: dict = {}
    engine = _make_engine(captured)
    # 每条数千字 × 8 轮，总量远超 llm_context_token_limit(30000) 预算。
    big = "这是一段很长的粘贴内容。" * 2000  # ~4 万字符/条
    contents = [
        ("user", "开场问题"),
        ("assistant", "开场回答"),
    ] + [
        ("user" if i % 2 == 0 else "assistant", f"第{i}轮：{big}")
        for i in range(8)
    ] + [
        ("user", "结尾提问"),
        ("assistant", "结尾回答"),
    ]
    logs = _make_logs("s-long", contents)
    original_line_count = len(contents)

    result = engine._attribute_session("s-long", logs)

    assert isinstance(result, AttributionResult)
    prompt_lines = [l for l in captured["prompt"].split("\n") if l.strip()]
    transcript_lines = [l for l in prompt_lines if _TRANSCRIPT_LINE_RE.match(l)]
    marker_lines = [
        l
        for l in prompt_lines
        if OMITTED_ANCHOR in l and not _TRANSCRIPT_LINE_RE.match(l)
    ]
    # 省略标记存在且唯一。
    assert len(marker_lines) == 1
    marker_line = marker_lines[0]
    omitted = int(re.search(r"\d+", marker_line).group(0))
    assert omitted >= 1
    # 省略数 = 总行数 - prompt 中实际保留的 transcript 行数。
    assert len(transcript_lines) + omitted == original_line_count
    # 位置正确：标记行恰在保留行序列中间——前段为头部、后段为尾部，
    # 各自 id 递增且头部最大 id 小于尾部最小 id（头尾裁剪语义）。
    marker_idx = prompt_lines.index(marker_line)
    head_ids = [
        int(m.group(1))
        for l in prompt_lines[:marker_idx]
        if (m := _ID_RE.search(l))
    ]
    tail_ids = [
        int(m.group(1))
        for l in prompt_lines[marker_idx + 1 :]
        if (m := _ID_RE.search(l))
    ]
    assert head_ids == sorted(head_ids)
    assert tail_ids == sorted(tail_ids)
    assert head_ids[-1] < tail_ids[0]
    # 首行与尾行都在 prompt 中，且 [#id] 标签完整。
    assert "user[#1]: 开场问题" in transcript_lines
    assert f"assistant[#{original_line_count}]: 结尾回答" in transcript_lines
    for line in transcript_lines:
        assert "[#" in line
    # system 已切换为省略版：省略条数回写进 system（只锚数字回写，
    # 不逐字锁替换措辞）。
    assert str(omitted) in captured["system"]


def test_tiny_budget_keeps_first_line_and_does_not_raise(monkeypatch):
    monkeypatch.setattr(settings, "llm_context_token_limit", 200)
    captured: dict = {}
    engine = _make_engine(captured)
    contents = [("user", "超长首行。" * 3000)] + [
        ("assistant" if i % 2 else "user", f"第{i}轮内容。" * 500) for i in range(6)
    ]
    logs = _make_logs("s-tiny", contents)

    result = engine._attribute_session("s-tiny", logs)  # 不应抛异常

    assert isinstance(result, AttributionResult)
    assert "user[#1]" in captured["prompt"]
