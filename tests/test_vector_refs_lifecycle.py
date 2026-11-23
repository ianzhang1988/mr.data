"""refs 审计链生命周期测试（改进 107 L2/L3）。

覆盖：
- L2：purge 维度时 refs 行保留、dimension_ids 单维移除（D-88，剩空才置 NULL），二次 purge 无副作用；
- L2 多维防御：dimension_ids=[1,2] 的行 purge 维度 1 后行保留且剩 [2]（D-1）；
- L3：_apply 的 event 分支同步登记 dialogue_vector_refs（source_type="event"）；
- L3：purge 第一阶段（经 refs 追踪）能覆盖 event 文档。
"""

import pytest

from mr_data.db.chroma import event_doc_id
from mr_data.models import DialogueLog, DialogueVectorRef, PersonalityEvent
from mr_data.offline import AttributionEngine
from mr_data.offline.attribution import purge_dimension_vectors

from conftest import DedupFakeLLM

pytestmark = pytest.mark.usefixtures("reset_pg_state")


def _seed_event_ref(pg, chroma_store, session_id):
    pg.create_session(session_id)
    log_id = pg.insert_dialogue(
        DialogueLog(session_id=session_id, role="assistant", content="旧事件")
    )
    doc_id = chroma_store.add_personality_event(
        PersonalityEvent(
            content="旧事件摘要",
            dimension_ids=[1],
            source_type="event",
            source_id="legacy",
        )
    )
    pg.insert_dialogue_vector_refs(
        log_id,
        [DialogueVectorRef(
            dialogue_log_id=log_id,
            vector_doc_id=doc_id,
            source_type="event",
            content="旧事件摘要",
            dimension_ids=[1],
        )],
    )
    return log_id, doc_id


def _refs_stats(pg):
    with pg._cursor() as cur:
        cur.execute(
            "SELECT count(*) AS total, count(dimension_ids) AS with_dim "
            "FROM dialogue_vector_refs"
        )
        return cur.fetchone()


def _apply_single_event_delta(pg, chroma_store, session_id, summary):
    """构造一条带 event_summary 的合法 delta 并执行 _apply（不经 run/两段式）。"""
    pg.create_session(session_id)
    pg.insert_dialogue(DialogueLog(session_id=session_id, role="user", content="测试输入"))
    assistant_id = pg.insert_dialogue(
        DialogueLog(session_id=session_id, role="assistant", content="测试回复")
    )
    logs = pg.get_recent_dialogues(session_id=session_id)
    llm = DedupFakeLLM(
        deltas=[{
            "dimension_id": 1,
            "delta_success": 1,
            "delta_failure": 0,
            "reason": "测试归因原因",
            "evidence_snippets": [],
            "event_summary": summary,
            "target_dialogue_log_id": assistant_id,
        }]
    )
    engine = AttributionEngine(pg_store=pg, chroma_store=chroma_store, llm=llm)
    result = engine._attribute_session(session_id, logs)
    assert result is not None
    applied, events, _ = engine._apply(result, session_id, logs)
    return assistant_id, logs, applied, events


def test_purge_twice_keeps_rows_and_is_noop(pg, chroma_store, test_session_id):
    """L2：purge 同维度二次调用无副作用——getter 返回空、行数不变、全 NULL。"""
    _seed_event_ref(pg, chroma_store, test_session_id)

    purge_dimension_vectors(pg, chroma_store, 1)
    purge_dimension_vectors(pg, chroma_store, 1)

    assert pg.get_dialogue_vector_refs_by_dimension(1) == []
    stats = _refs_stats(pg)
    assert stats["total"] == 1
    assert stats["with_dim"] == 0
    assert chroma_store.get_personality_event_ids_by_dimension(1) == []


def test_purge_removes_single_dimension_from_multi_dim_row(pg, chroma_store, test_session_id):
    """D-1：多维行 purge 单个维度时行保留、仅从 CSV 移除该维度（单维移除语义）。"""
    _, doc_id = _seed_event_ref(pg, chroma_store, test_session_id)
    with pg._cursor(commit=True) as cur:
        cur.execute(
            "UPDATE dialogue_vector_refs SET dimension_ids = '1,2' WHERE vector_doc_id = %s",
            (doc_id,),
        )

    purge_dimension_vectors(pg, chroma_store, 1)

    with pg._cursor() as cur:
        cur.execute(
            "SELECT dimension_ids FROM dialogue_vector_refs WHERE vector_doc_id = %s",
            (doc_id,),
        )
        row = cur.fetchone()
    assert row["dimension_ids"] == "2"
    assert pg.get_dialogue_vector_refs_by_dimension(1) == []
    assert len(pg.get_dialogue_vector_refs_by_dimension(2)) == 1

    purge_dimension_vectors(pg, chroma_store, 2)

    stats = _refs_stats(pg)
    assert stats["total"] == 1
    assert stats["with_dim"] == 0
    assert pg.get_dialogue_vector_refs_by_dimension(2) == []


def test_apply_registers_event_ref(pg, chroma_store, test_session_id):
    """L3：_apply 的 event 分支复用 evidence 登记路径落 PG refs 行。"""
    summary = "测试事件摘要"
    assistant_id, _, applied, events = _apply_single_event_delta(
        pg, chroma_store, test_session_id, summary
    )
    assert applied == 1

    refs = pg.get_dialogue_vector_refs_by_dimension(1)
    assert len(refs) == 1
    ref = refs[0]
    assert ref.source_type == "event"
    assert ref.content == summary
    assert ref.vector_doc_id == event_doc_id(assistant_id, 1, summary)
    assert ref.dialogue_log_id == assistant_id
    assert [e.source_type for e in events] == ["event"]


def test_purge_covers_event_docs_via_refs(pg, chroma_store, test_session_id):
    """L3：event 文档入 Chroma 后经 refs 登记，purge 第一阶段（refs 追踪）能删到它。"""
    summary = "将被 purge 的事件"
    assistant_id, logs, _, events = _apply_single_event_delta(
        pg, chroma_store, test_session_id, summary
    )
    engine = AttributionEngine(pg_store=pg, chroma_store=chroma_store, llm=DedupFakeLLM(deltas=[]))
    engine._flush_post_commit_chroma(test_session_id, logs, events, [])

    event_doc = event_doc_id(assistant_id, 1, summary)
    assert event_doc in chroma_store.get_personality_event_ids_by_dimension(1)

    purge_dimension_vectors(pg, chroma_store, 1)

    assert event_doc not in chroma_store.get_personality_event_ids_by_dimension(1)
    stats = _refs_stats(pg)
    assert stats["total"] == 1
    assert stats["with_dim"] == 0
