"""性格维度淘汰规则测试（比率 + 最小样本量）。

覆盖：
- 失败数高但成功数足够高 → 比率不达标，不停用；
- 失败比率达阈值且总样本量达标 → 停用并清理向量；
- 总样本量不足 → 即使比率 100% 也不停用；
- 核心维度豁免停用。
"""

import pytest

from mr_data.config import settings
from mr_data.db import PostgresStore
from mr_data.models import DialogueLog, DialogueVectorRef, PersonalityEvent
from mr_data.offline import AttributionEngine
from mr_data.offline.attribution import AttributionResult, DimensionDelta

from conftest import FakeLLMClient

pytestmark = pytest.mark.usefixtures("reset_pg_state")


class _SingleFailureDeltaLLM(FakeLLMClient):
    """自包含桩：AttributionResult 恰好返回一条 dim 1 的 failure delta。

    停用检查在归因批内按「本批触碰到的维度」执行（attribution.py 的
    per-delta 循环尾部）：空 deltas 根本不会触发检查；而共享
    FakeLLMClient 的默认应答会给 dim 1 塞一条 success delta，使
    run() 后的实际比率偏离 SQL 名义值。本桩让输入精确可控：
    SQL 设 6 败，本批再 +1 败，最终 7/10 = 0.7。
    """

    def structured_chat(self, messages, response_format, temperature=0.2):
        if response_format.__name__ == "AttributionResult":
            return {
                "deltas": [
                    {
                        "dimension_id": 1,
                        "delta_success": 0,
                        "delta_failure": 1,
                        "reason": "测试归因原因",
                        "evidence_snippets": [],
                        "relation_to_personality": "体现",
                        "target_dialogue_log_id": None,
                    }
                ]
            }
        return super().structured_chat(messages, response_format, temperature)


def _setup_closed_session(pg: PostgresStore, session_id: str) -> int:
    pg.create_session(session_id)
    pg.insert_dialogue(DialogueLog(session_id=session_id, role="user", content="测试输入"))
    assistant_id = pg.insert_dialogue(
        DialogueLog(session_id=session_id, role="assistant", content="测试回复")
    )
    pg.close_session(session_id)
    return assistant_id


def _seed_evidence(pg: PostgresStore, chroma_store, session_id: str):
    dummy_id = pg.insert_dialogue(
        DialogueLog(session_id=session_id, role="assistant", content="legacy")
    )
    event = PersonalityEvent(
        content="即将被清理的旧证据",
        dimension_ids=[1],
        source_type="evidence",
        source_id="legacy",
    )
    doc_id = chroma_store.add_personality_event(event)
    pg.insert_dialogue_vector_refs(
        dummy_id,
        [
            DialogueVectorRef(
                dialogue_log_id=dummy_id,
                vector_doc_id=doc_id,
                source_type="evidence",
                content=event.content,
                dimension_ids=[1],
            )
        ],
    )
    return doc_id


def test_high_success_count_avoids_deactivation(
    fake_llm, pg, chroma_store, temp_log_dir, test_session_id
):

    with pg._cursor(commit=True) as cur:
        cur.execute(
            "UPDATE personality_dimensions SET core = FALSE, success_count = 1000, failure_count = 5 WHERE id = 1"
        )

    _setup_closed_session(pg, test_session_id)
    engine = AttributionEngine(pg_store=pg, chroma_store=chroma_store, llm=fake_llm)
    engine.run()

    dim = pg.get_dimension(1)
    assert dim is not None
    assert dim.active is True


def test_ratio_and_min_samples_trigger_deactivation_and_purge(
    pg, chroma_store, temp_log_dir, test_session_id
):
    """比率贴阈值上边界（0.7 > 0.6）+ 样本量恰好达标（10）触发停用，
    并清理 PG refs 与 Chroma 向量。用 _SingleFailureDeltaLLM 使输入自包含。"""
    pg.create_session(test_session_id)

    doc_id = _seed_evidence(pg, chroma_store, test_session_id)

    with pg._cursor(commit=True) as cur:
        cur.execute(
            "UPDATE personality_dimensions SET core = FALSE, success_count = %s, failure_count = %s WHERE id = 1",
            (3, 6),
        )

    _setup_closed_session(pg, test_session_id)
    engine = AttributionEngine(pg_store=pg, chroma_store=chroma_store, llm=_SingleFailureDeltaLLM())
    engine.run()

    dim = pg.get_dimension(1)
    assert dim is not None
    assert dim.active is False
    assert dim.failure_count == 7
    assert len(pg.get_dialogue_vector_refs_by_dimension(1)) == 0
    assert doc_id not in chroma_store.get_personality_event_ids_by_dimension(1)
    # D-88：purge 只置 NULL 保留行与快照，不 DELETE——行数不减、dimension_ids 全 NULL
    with pg._cursor() as cur:
        cur.execute(
            "SELECT count(*) AS total, count(dimension_ids) AS with_dim "
            "FROM dialogue_vector_refs"
        )
        row = cur.fetchone()
    assert row["total"] == 1
    assert row["with_dim"] == 0


def test_same_batch_multiple_deltas_crossing_threshold_once(
    pg, chroma_store, temp_log_dir, test_session_id, monkeypatch, caplog
):
    """T-10：同批多条 delta 命中同维度、累计 failure_delta 恰跨阈值——
    停用只发生一次的效果、purge 幂等（不重复删向量）、adjustment_logs 逐条都在。

    SQL 设 4 成 6 败（10 样本，比率恰 0.6 不触发）；批内 3 条 delta 各 +1 败：
    第一条后即 7/11 > 0.6 跨阈值。注意：现行实现按 delta 逐条做淘汰检查，
    deactivate 与 pending_purge 会逐条重复登记（[1, 1, 1]）——因 deactivate 与
    purge 本身幂等，净效果等同一次；此处锁定「净效果恰一次」语义，
    重复登记行为已在测试报告 T-10 中记录、待裁决。
    """
    from conftest import capture_events, open_log_propagation

    pg.create_session(test_session_id)
    doc_id = _seed_evidence(pg, chroma_store, test_session_id)

    with pg._cursor(commit=True) as cur:
        cur.execute(
            "UPDATE personality_dimensions SET core = FALSE, success_count = 4, failure_count = 6 WHERE id = 1"
        )

    assistant_id = _setup_closed_session(pg, test_session_id)
    logs = pg.get_recent_dialogues(session_id=test_session_id)

    result = AttributionResult(
        deltas=[
            DimensionDelta(
                dimension_id=1,
                delta_failure=1,
                reason=f"同批失败归因 {i}",
                target_dialogue_log_id=assistant_id,
            )
            for i in range(3)
        ]
    )
    engine = AttributionEngine(pg_store=pg, chroma_store=chroma_store, llm=None)

    open_log_propagation(caplog, monkeypatch, "mr_data.offline")
    applied, pending_events, pending_purge = engine._apply(result, test_session_id, logs)
    assert applied == 3
    # 逐 delta 淘汰检查：pending_purge 登记 3 次（幂等，净效果一次）
    assert sorted(pending_purge) == [1, 1, 1]
    deactivated = capture_events(caplog, "offline.dimension_deactivated")
    assert len(deactivated) == 3  # 同上：逐条登记，净效果一次

    dim = pg.get_dimension(1)
    assert dim is not None
    assert dim.active is False
    assert dim.success_count == 4
    assert dim.failure_count == 9  # 6 + 3，三条 delta 全部落账
    with pg._cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS c FROM adjustment_logs WHERE dimension_id = 1"
        )
        assert cur.fetchone()["c"] == 3  # 去重不丢审计：三条 adjustment 都在

    # flush（purge 重复执行亦幂等）：Chroma 向量清空、refs 置 NULL、行保留
    engine._flush_post_commit_chroma(test_session_id, logs, pending_events, pending_purge)
    assert doc_id not in chroma_store.get_personality_event_ids_by_dimension(1)
    with pg._cursor() as cur:
        cur.execute(
            "SELECT count(*) AS total, count(dimension_ids) AS with_dim "
            "FROM dialogue_vector_refs"
        )
        row = cur.fetchone()
    assert row["total"] == 1
    assert row["with_dim"] == 0


def test_insufficient_samples_avoid_deactivation(
    fake_llm, pg, chroma_store, temp_log_dir, test_session_id
):

    with pg._cursor(commit=True) as cur:
        cur.execute(
            "UPDATE personality_dimensions SET core = FALSE, success_count = 0, failure_count = 2 WHERE id = 1"
        )

    _setup_closed_session(pg, test_session_id)
    engine = AttributionEngine(pg_store=pg, chroma_store=chroma_store, llm=fake_llm)
    engine.run()

    dim = pg.get_dimension(1)
    assert dim is not None
    assert dim.active is True


def test_core_dimension_exempt_from_deactivation(
    fake_llm, pg, chroma_store, temp_log_dir, test_session_id
):

    with pg._cursor(commit=True) as cur:
        cur.execute(
            "UPDATE personality_dimensions SET core = TRUE, success_count = 0, failure_count = %s WHERE id = 1",
            (settings.failure_min_samples,),
        )

    _setup_closed_session(pg, test_session_id)
    engine = AttributionEngine(pg_store=pg, chroma_store=chroma_store, llm=fake_llm)
    engine.run()

    dim = pg.get_dimension(1)
    assert dim is not None
    assert dim.core is True
    assert dim.active is True
