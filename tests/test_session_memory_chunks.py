"""chunk_dialogue_logs 分段逻辑的纯单元测试（不依赖 DB fixtures）。"""

from datetime import datetime, timezone

import pytest

from mr_data.models import DialogueLog
from mr_data.db.chunking import chunk_dialogue_logs


def _make_logs(contents: list[str], session_id: str = "s1") -> list[DialogueLog]:
    """构造对话日志，role 交替 user/assistant，id 从 1 递增；created_at 均为 None，
    排序逻辑下保持传入顺序。"""
    return [
        DialogueLog(
            id=i + 1,
            session_id=session_id,
            role="user" if i % 2 == 0 else "assistant",
            content=content,
        )
        for i, content in enumerate(contents)
    ]


def test_short_session_single_chunk():
    logs = _make_logs(["你好", "你好呀", "今天天气如何", "晴天"])
    chunks = chunk_dialogue_logs(logs, max_chars=1200, overlap_lines=2)

    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk.chunk_index == 0
    assert chunk.content.split("\n") == [
        "user: 你好",
        "assistant: 你好呀",
        "user: 今天天气如何",
        "assistant: 晴天",
    ]
    assert chunk.first_dialogue_log_id == 1
    assert chunk.last_dialogue_log_id == 4


@pytest.mark.parametrize("overlap_lines", [2, 1, 0])
def test_long_session_multiple_chunks_with_overlap(overlap_lines):
    # 每行 "user: "/"assistant: " + 40 字符内容；两行合计 97~98 字符已接近
    # max_chars=100，overlap 行计入预算后每段最多再容纳 1 行新内容
    logs = _make_logs(["x" * 40] * 6)
    chunks = chunk_dialogue_logs(logs, max_chars=100, overlap_lines=overlap_lines)

    # 不变式：段内容（含 overlap 行与行间换行符）严格 ≤ 预算
    for chunk in chunks:
        assert len(chunk.content) <= 100

    # 各段实际覆盖的首尾 log id（overlap 行不计入覆盖范围）
    if overlap_lines:
        # overlap>=1 时：首段覆盖 2 行，其后每段结转 overlap 后仅剩 1 行预算
        assert len(chunks) == 5
        covered = [(c.first_dialogue_log_id, c.last_dialogue_log_id) for c in chunks]
        assert covered == [(1, 2), (3, 3), (4, 4), (5, 5), (6, 6)]
    else:
        assert len(chunks) == 3
        covered = [(c.first_dialogue_log_id, c.last_dialogue_log_id) for c in chunks]
        assert covered == [(1, 2), (3, 4), (5, 6)]
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))

    # 相邻段之间的关系：overlap>=1 时前一段末行 == 后一段首行；overlap=0 时无重叠行
    all_lines: list[str] = []
    for prev, nxt in zip(chunks, chunks[1:]):
        prev_lines = prev.content.split("\n")
        next_lines = nxt.content.split("\n")
        if overlap_lines:
            # overlap 行也要贡献到 content
            assert next_lines[0] == prev_lines[-1]
            assert len(next_lines) >= 2
        else:
            assert next_lines[0] != prev_lines[-1]
    for chunk in chunks:
        all_lines.extend(chunk.content.split("\n"))
    if not overlap_lines:
        # 无重叠时拼接后行序与原会话一致
        assert all_lines == [
            f"{'user' if i % 2 == 0 else 'assistant'}: {'x' * 40}" for i in range(6)
        ]


def test_overlong_single_line_split_at_sentence_boundary():
    """单行超预算且有句读：在预算内最后一个句号处下刀，各段 ≤ 预算且共享原 log id。"""
    content = "第一句。" * 20  # 80 字符，加 "assistant: " 前缀整行 91 > 50
    logs = _make_logs(["短问", content])
    chunks = chunk_dialogue_logs(logs, max_chars=50, overlap_lines=0)

    assert len(chunks) == 3  # log1 一段 + log2 切两段
    assert (chunks[0].first_dialogue_log_id, chunks[0].last_dialogue_log_id) == (1, 1)
    for chunk in chunks[1:]:
        assert (chunk.first_dialogue_log_id, chunk.last_dialogue_log_id) == (2, 2)
        assert len(chunk.content) <= 50
    # 按句号下刀：第一段以句号结尾，拼接后还原原始行
    assert chunks[1].content.endswith("。")
    assert chunks[1].content + chunks[2].content == f"assistant: {content}"


def test_overlong_single_line_hard_cut_without_punctuation():
    """单行超预算且无句读：按预算硬切，各段 ≤ 预算且共享原 log id。"""
    content = "x" * 120
    logs = _make_logs([content])
    chunks = chunk_dialogue_logs(logs, max_chars=50, overlap_lines=0)

    assert len(chunks) == 3  # "user: " + 120 = 126 → 50/50/26
    for chunk in chunks:
        assert len(chunk.content) <= 50
        assert (chunk.first_dialogue_log_id, chunk.last_dialogue_log_id) == (1, 1)
    assert "".join(c.content for c in chunks) == f"user: {content}"


def test_overlong_split_still_overlaps_into_next_chunk():
    """切分后的后续段照常享受 overlap：段首携带前段末行（overlap 计入预算）。

    长行 62 字符按预算 50 硬切为 50+12 两个片段；片段 greedily 占满预算，
    结转时被丢弃，overlap 由后续普通行承接。
    """
    logs = _make_logs(["x" * 56, "c" * 14, "d" * 18])
    chunks = chunk_dialogue_logs(logs, max_chars=50, overlap_lines=1)

    for chunk in chunks:
        assert len(chunk.content) <= 50
    assert len(chunks) == 3
    # 前两个片段拼接还原原始长行
    assert chunks[0].content + chunks[1].content.split("\n")[0] == f"user: {'x' * 56}"

    last = chunks[-1]
    last_lines = last.content.split("\n")
    assert last.last_dialogue_log_id == 3
    assert last_lines[-1] == "user: dddddddddddddddddd"
    # 段首为前段末行（overlap）
    prev_lines = chunks[-2].content.split("\n")
    assert last_lines[0] == prev_lines[-1]
    assert last_lines[0] == "assistant: cccccccccccccc"


def test_overlap_lines_counted_toward_char_budget():
    """长行场景：段首 overlap 行计入字符预算，段内容（含 overlap）严格 ≤ max_chars。

    每行 "user: "/"assistant: " + 120 字符内容（126~131 字符/行），
    max_chars=400 时每段容纳 3 行：覆盖 1 行新内容 + 2 行 overlap
    （若 overlap 不计入预算，段内容将达 ~600 字符，超出嵌入窗口）。
    """
    logs = _make_logs(["x" * 120] * 6)
    chunks = chunk_dialogue_logs(logs, max_chars=400, overlap_lines=2)

    assert len(chunks) == 4
    for chunk in chunks:
        assert len(chunk.content) <= 400
    # 覆盖范围首尾衔接（overlap 行不计入覆盖范围，log 全覆盖无重复）
    assert chunks[0].first_dialogue_log_id == 1
    assert chunks[-1].last_dialogue_log_id == 6
    for prev, nxt in zip(chunks, chunks[1:]):
        assert nxt.first_dialogue_log_id == prev.last_dialogue_log_id + 1
        # 相邻段 overlap 语义仍在：后段首 2 行 == 前段末 2 行
        assert nxt.content.split("\n")[:2] == prev.content.split("\n")[-2:]


def test_overlap_lines_dropped_when_exceeding_budget():
    """边界：两条 overlap 行合计 ≥ max_chars（最坏 400 + 2×400 = 1200）时，
    逐级丢弃最旧 overlap 行（极端情况清空），段内容 ≤ 预算不变式仍成立。"""
    # 单行 796 字符预切分为 400 + 396 两个片段 + 一条短行
    logs = _make_logs(["x" * 790, "后续"])
    chunks = chunk_dialogue_logs(logs, max_chars=400, overlap_lines=2)

    # 每个片段独占一段：overlap 行因合计 ≥ 预算被全部丢弃
    assert len(chunks) == 3
    for chunk in chunks:
        assert len(chunk.content) <= 400
        assert len(chunk.content.split("\n")) == 1
    # 拼接后还原原始行（片段连续、无丢失）
    assert chunks[0].content + chunks[1].content == f"user: {'x' * 790}"
    assert chunks[2].content == "assistant: 后续"
    assert chunks[2].last_dialogue_log_id == 2

    # 另一条路径：多条近预算长行（每条 386/391 字符）连续出现，
    # 结转的两条 overlap 长行合计 778 ≥ 400，同样被逐级丢弃。
    logs = _make_logs(["x" * 380] * 4)
    chunks = chunk_dialogue_logs(logs, max_chars=400, overlap_lines=2)

    assert len(chunks) == 4
    for chunk in chunks:
        assert len(chunk.content) <= 400
    assert [c.last_dialogue_log_id for c in chunks] == [1, 2, 3, 4]


def test_chunk_dialogue_logs_tiebreaks_by_id_asc():
    """created_at 相同的日志按 id 升序排列（与 SQL id DESC 取数后翻转一致）。"""
    same_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    logs = [
        DialogueLog(id=2, session_id="s", role="assistant", content="答", created_at=same_time),
        DialogueLog(id=1, session_id="s", role="user", content="问", created_at=same_time),
    ]
    chunks = chunk_dialogue_logs(logs, max_chars=1000, overlap_lines=0)
    assert len(chunks) == 1
    assert chunks[0].content == "user: 问\nassistant: 答"


def test_chunk_dialogue_logs_tolerates_none_created_at():
    """created_at 为 None 的日志排最后，且不与有时间的日志发生类型比较。"""
    timed = datetime(2026, 1, 1, tzinfo=timezone.utc)
    logs = [
        DialogueLog(id=2, session_id="s", role="assistant", content="无时间"),
        DialogueLog(id=1, session_id="s", role="user", content="有时间", created_at=timed),
    ]
    chunks = chunk_dialogue_logs(logs, max_chars=1000, overlap_lines=0)
    assert chunks[0].content == "user: 有时间\nassistant: 无时间"
