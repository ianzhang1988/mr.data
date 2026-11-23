"""改进 69：run() 无待处理会话时不再早退，记忆过期清理（prune）仍须执行。"""

from unittest.mock import MagicMock

from mr_data.config import settings
from mr_data.offline.attribution import AttributionEngine


def test_run_prunes_stale_memories_when_no_sessions():
    """list_closed_sessions_with_unprocessed 返回空列表时，prune 仍被调用一次。"""
    pg = MagicMock()
    pg.list_closed_sessions_with_unprocessed.return_value = []
    chroma = MagicMock()
    llm = MagicMock()

    engine = AttributionEngine(pg_store=pg, chroma_store=chroma, llm=llm)
    engine.run()

    chroma.prune_stale_memories.assert_called_once_with(
        settings.memory_dialogue_retention_days,
        settings.memory_min_recall_count,
    )


def test_run_completes_when_prune_raises(caplog, monkeypatch):
    """X-2（改进 111）：prune 抛异常不穿透 run()——offline.completed 照常发射，
    记 offline.prune_failed warning、pruned_memories 记 0。"""
    from conftest import capture_events, open_log_propagation

    pg = MagicMock()
    pg.list_closed_sessions_with_unprocessed.return_value = []
    chroma = MagicMock()
    chroma.prune_stale_memories.side_effect = RuntimeError("chroma down")
    llm = MagicMock()

    engine = AttributionEngine(pg_store=pg, chroma_store=chroma, llm=llm)
    # 须在引擎构造后打开传播：get_logger 惰性配置会把 propagate 重置回 False
    open_log_propagation(caplog, monkeypatch, "mr_data.offline")
    engine.run()  # 不穿透即通过

    completed = capture_events(caplog, "offline.completed")
    assert len(completed) == 1
    assert completed[0].details["pruned_memories"] == 0
    failed = capture_events(caplog, "offline.prune_failed")
    assert len(failed) == 1
    assert "chroma down" in failed[0].details["error"]
