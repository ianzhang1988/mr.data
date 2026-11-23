"""改进 65：对话排序 tiebreaker 的 PG 集成用例。

纯 chunk 单测（tiebreak/tolerates_none_created_at）已并入
tests/test_session_memory_chunks.py，本文件只留依赖 PG 的取数排序用例。
"""

import pytest

from mr_data.models import DialogueLog


@pytest.mark.usefixtures("reset_pg_state")
def test_get_recent_dialogues_tiebreaks_by_id_desc(test_session_id, pg):
    """同事务插入的两条对话 created_at 相同（NOW() 是事务时间），
    查询必须按 id DESC 确定性排序，后插入的（assistant）排在前面。"""
    pg.create_session(test_session_id)

    with pg.transaction():
        user_id = pg.insert_dialogue(
            DialogueLog(session_id=test_session_id, role="user", content="问")
        )
        assistant_id = pg.insert_dialogue(
            DialogueLog(session_id=test_session_id, role="assistant", content="答")
        )

    logs = pg.get_recent_dialogues(session_id=test_session_id, limit=10)
    assert [log.id for log in logs] == [assistant_id, user_id]
