"""Chat HTTP API 端点测试（chat-http-api 计划 §3/§5/§10）。

TestClient + create_app(graph=...) 注入 FakeLLM/真实 pgembed：
断言响应形状（reply/references/events）、错误码全集、关会话后 PG 最终状态。
契约样例与 doc/chat-http-api.md §3 对齐（机器消费格式 = 稳定契约，精确锁定）。
"""

import threading
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import mr_data.server.app as server_app
from mr_data.config import settings
from mr_data.db import PostgresStore
from mr_data.logging import reset_loggers
from mr_data.online import DialogueGraph
from mr_data.runtime import Runtime
from mr_data.server import create_app

from conftest import capture_events, open_log_propagation

pytestmark = pytest.mark.usefixtures("reset_pg_state")


@pytest.fixture
def api(fake_llm, pg, chroma_store):
    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=fake_llm,
        enable_web_search=False,
    )
    app = create_app(graph=graph)
    return TestClient(app), graph, pg


def _error_code(response) -> str:
    body = response.json()
    assert set(body["error"].keys()) == {"code", "message"}
    return body["error"]["code"]


def test_health(api):
    client, _, _ = api
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_create_session_generates_uuid_and_persists(api):
    client, _, pg = api
    r = client.post("/sessions", json={})
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "active"
    assert pg.get_session(body["session_id"]) is not None


def test_create_session_with_explicit_id_and_conflict(api):
    client, _, _ = api
    r1 = client.post("/sessions", json={"session_id": "sess-x"})
    assert r1.status_code == 201
    assert r1.json()["session_id"] == "sess-x"

    r2 = client.post("/sessions", json={"session_id": "sess-x"})
    assert r2.status_code == 409
    assert _error_code(r2) == "session_already_exists"


def test_get_session_shape_and_not_found(api):
    client, _, _ = api
    missing = client.get("/sessions/nope")
    assert missing.status_code == 404
    assert _error_code(missing) == "session_not_found"

    sid = client.post("/sessions", json={}).json()["session_id"]
    r = client.get(f"/sessions/{sid}")
    assert r.status_code == 200
    body = r.json()
    assert body["session_id"] == sid
    assert body["status"] == "active"
    assert body["rating"] is None
    assert body["rating_comment"] is None
    assert body["attribution_attempts"] == 0
    assert body["created_at"]
    assert body["closed_at"] is None


def test_message_round_trip_with_events_and_persistence(api):
    client, _, pg = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    r = client.post(
        f"/sessions/{sid}/message",
        json={"content": "你好"},
        params={"include_events": "true"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["session_id"] == sid
    assert body["reply"]
    assert isinstance(body["references"], list)
    assert body["log_level"] == "info"
    names = [e["event"] for e in body["events"]]
    assert names[0] == "chat.start"
    assert names[-1] == "chat.turn"

    logs = pg.get_recent_dialogues(session_id=sid)
    assert sorted(log.role for log in logs) == ["assistant", "user"]

    # 第二轮：服务端自动衔接历史（用户输入之后是 assistant 回复）
    r2 = client.post(
        f"/sessions/{sid}/message",
        json={"content": "接着问"},
        params={"include_events": "true"},
    )
    assert r2.status_code == 200
    logs = pg.get_recent_dialogues(session_id=sid)
    assert len(logs) == 4
    by_time = sorted(
        logs,
        key=lambda log: (log.created_at is None, log.created_at or log.id, log.id or 0),
    )
    assert by_time[-2].role == "user" and by_time[-2].content == "接着问"
    assert by_time[-1].role == "assistant"


def test_message_without_include_events_omits_log_fields(api):
    client, _, _ = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    r = client.post(f"/sessions/{sid}/message", json={"content": "你好"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply"]
    assert "events" not in body
    assert "log_level" not in body


def test_include_events_reflects_logger_level(fake_llm, pg, chroma_store, monkeypatch):
    # 定案语义（chat-http-api §3.5/§4）：events 是带 event 标记的日志行的镜像，
    # 按 logger 级别过滤；log_level 回显当前生效级别，驱动方据此判断可见范围。
    monkeypatch.setattr(settings, "log_level", "warning")
    reset_loggers()  # 清 _CONFIGURED，让新 graph 的 get_logger 按新级别重建
    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=fake_llm,
        enable_web_search=False,
    )
    client = TestClient(create_app(graph=graph))
    sid = client.post("/sessions", json={}).json()["session_id"]

    r = client.post(
        f"/sessions/{sid}/message",
        json={"content": "你好"},
        params={"include_events": "true"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["log_level"] == "warning"
    # 正常轮次的管道事件全是 INFO 级，warning 级别下镜像为空——这是预期行为。
    assert body["events"] == []


def test_message_rejects_invalid_empty_and_missing_content(api):
    client, _, _ = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    for payload in ({}, {"content": ""}, {"content": "   "}):
        r = client.post(f"/sessions/{sid}/message", json=payload)
        assert r.status_code == 400
        assert _error_code(r) == "invalid_message"


def test_message_rejects_missing_body(api):
    client, _, _ = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    r = client.post(f"/sessions/{sid}/message")
    assert r.status_code == 400
    assert _error_code(r) == "invalid_message"


def test_message_rejects_null_body(api):
    client, _, _ = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    r = client.post(
        f"/sessions/{sid}/message",
        content=b"null",
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400
    assert _error_code(r) == "invalid_message"


def test_message_field_type_error_returns_unified_422(api):
    client, _, _ = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    r = client.post(f"/sessions/{sid}/message", json={"content": 123})
    assert r.status_code == 422
    assert _error_code(r) == "invalid_request"


def test_offline_reuses_runtime_engine_without_rebuilding(monkeypatch):
    # 改进 94：默认装配路径直接复用 runtime.offline_engine，不重复构造引擎。
    sentinel_engine = MagicMock(name="offline_engine")
    fake_graph = MagicMock(name="graph")
    fake_graph.pg.dsn = "postgresql://fake"
    runtime = Runtime(
        graph=fake_graph,
        pg=MagicMock(name="pg"),
        offline_engine=sentinel_engine,
        scheduler=None,
        startup_warnings=[],
    )
    monkeypatch.setattr(server_app, "build_runtime", lambda: runtime)
    engine_ctor = MagicMock(name="AttributionEngine")
    monkeypatch.setattr(server_app, "AttributionEngine", engine_ctor)

    captured = {}

    def fake_guarded_offline_run(engine, dsn, source):
        captured.update(engine=engine, dsn=dsn, source=source)
        return "completed"

    monkeypatch.setattr(server_app, "guarded_offline_run", fake_guarded_offline_run)

    with TestClient(server_app.create_app()) as client:
        r = client.post("/offline", json={})
    assert r.status_code == 200
    assert r.json() == {"status": "completed"}
    assert captured["engine"] is sentinel_engine
    assert captured["source"] == "http"
    assert engine_ctor.call_count == 0


@pytest.mark.parametrize(
    ("outcome", "status", "code"),
    [
        ("busy", 409, "offline_busy"),
        # locked 与 busy 共用错误码 offline_busy（app.py:275-278，仅 message
        # 携带 outcome 区分），无 offline_locked 码——按实现锁定。
        ("locked", 409, "offline_busy"),
        ("failed", 500, "offline_failed"),
    ],
)
def test_offline_busy_locked_failed_http_mapping(monkeypatch, outcome, status, code):
    # T-1：guarded_offline_run 三态 → HTTP 状态码/错误码映射（对齐
    # test_offline_reuses_runtime_engine_without_rebuilding 的 spy 形态）。
    fake_graph = MagicMock(name="graph")
    fake_graph.pg.dsn = "postgresql://fake"
    runtime = Runtime(
        graph=fake_graph,
        pg=MagicMock(name="pg"),
        offline_engine=MagicMock(name="offline_engine"),
        scheduler=None,
        startup_warnings=[],
    )
    monkeypatch.setattr(server_app, "build_runtime", lambda: runtime)
    monkeypatch.setattr(
        server_app, "guarded_offline_run", lambda *a, **k: outcome
    )

    with TestClient(server_app.create_app()) as client:
        r = client.post("/offline", json={})
    assert r.status_code == status
    assert _error_code(r) == code


def test_offline_engine_none_returns_500(monkeypatch):
    # T-3：runtime.offline_engine 为 None（装配期引擎不可用）→ /offline
    # 500 offline_failed（app.py:270-271，仅补 HTTP 层断言）。
    fake_graph = MagicMock(name="graph")
    fake_graph.pg.dsn = "postgresql://fake"
    runtime = Runtime(
        graph=fake_graph,
        pg=MagicMock(name="pg"),
        offline_engine=None,
        scheduler=None,
        startup_warnings=[],
    )
    monkeypatch.setattr(server_app, "build_runtime", lambda: runtime)

    with TestClient(server_app.create_app()) as client:
        r = client.post("/offline", json={})
    assert r.status_code == 500
    assert _error_code(r) == "offline_failed"


def test_startup_warnings_emitted_as_server_event(monkeypatch, caplog):
    # T-2：装配期 startup_warnings 非空 → 工厂阶段记 server.startup_warning
    # 结构化事件，details.warning 携带原文案（app.py:117-121）。
    fake_graph = MagicMock(name="graph")
    fake_graph.pg.dsn = "postgresql://fake"
    runtime = Runtime(
        graph=fake_graph,
        pg=MagicMock(name="pg"),
        offline_engine=MagicMock(name="offline_engine"),
        scheduler=None,
        startup_warnings=["test warning"],
    )
    monkeypatch.setattr(server_app, "build_runtime", lambda: runtime)
    open_log_propagation(caplog, monkeypatch, "mr_data.server")

    with TestClient(server_app.create_app()):
        pass

    events = capture_events(caplog, "server.startup_warning")
    assert len(events) == 1
    assert getattr(events[0], "details", None) == {"warning": "test warning"}


def test_lifespan_starts_and_stops_scheduler(monkeypatch):
    # 调度器在 lifespan startup 启动、shutdown 停止（与工厂调用解耦，
    # 工厂被调用但 app 未 serve 时不启动调度器；TestClient 须用 with 才跑 lifespan）。
    fake_graph = MagicMock(name="graph")
    fake_graph.pg.dsn = "postgresql://fake"
    stop_event = threading.Event()
    started: list[bool] = []

    class FakeScheduler:
        def start(self):
            started.append(True)

        def stop(self):
            stop_event.set()

    runtime = Runtime(
        graph=fake_graph,
        pg=MagicMock(name="pg"),
        offline_engine=MagicMock(name="offline_engine"),
        scheduler=FakeScheduler(),
        startup_warnings=[],
    )
    monkeypatch.setattr(server_app, "build_runtime", lambda: runtime)

    app = server_app.create_app()
    assert started == []  # 工厂阶段不启动
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert started == [True]  # lifespan startup 已启动
    assert stop_event.is_set()  # shutdown 段已停止


def test_lifespan_closes_leftover_active_sessions(pg, chroma_store, fake_llm):
    """改进 C.11：server lifespan startup 清扫全部崩溃遗留 active 会话
    （注入路径与默认路径统一；server 无会话游标，active 即上进程残骸）。"""
    pg.create_session("leftover-1")
    pg.create_session("leftover-2")
    graph = DialogueGraph(
        pg_store=pg,
        chroma_store=chroma_store,
        llm=fake_llm,
        enable_web_search=False,
    )

    with TestClient(create_app(graph=graph)):
        assert pg.list_active_sessions() == []  # startup 段已清扫

    for sid in ("leftover-1", "leftover-2"):
        session = pg.get_session(sid)
        assert session.status == "closed"
        assert session.closed_at is not None


def test_message_to_missing_or_closed_session(api):
    client, _, _ = api
    missing = client.post("/sessions/ghost/message", json={"content": "hi"})
    assert missing.status_code == 404
    assert _error_code(missing) == "session_not_found"

    sid = client.post("/sessions", json={}).json()["session_id"]
    client.post(f"/sessions/{sid}/close", json={})
    closed = client.post(f"/sessions/{sid}/message", json={"content": "hi"})
    assert closed.status_code == 409
    assert _error_code(closed) == "session_closed"


def test_message_chat_turn_failure_returns_500(api):
    client, graph, _ = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    original = graph.chat
    graph.chat = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        r = client.post(f"/sessions/{sid}/message", json={"content": "hi"})
    finally:
        graph.chat = original
    assert r.status_code == 500
    assert _error_code(r) == "chat_turn_failed"


def test_close_without_rating_enters_offline_candidates(api):
    client, _, pg = api
    sid = client.post("/sessions", json={}).json()["session_id"]
    client.post(f"/sessions/{sid}/message", json={"content": "你好"})

    r = client.post(f"/sessions/{sid}/close", json={})
    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "status": "closed"}

    session = pg.get_session(sid)
    assert session.status == "closed"
    assert session.closed_at is not None
    candidates = pg.list_closed_sessions_with_unprocessed()
    assert any(s.id == sid for s in candidates)


def test_close_with_rating_persisted(api):
    client, _, pg = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    r = client.post(
        f"/sessions/{sid}/close", json={"rating": {"score": 2, "comment": "很好"}}
    )
    assert r.status_code == 200
    session = pg.get_session(sid)
    assert session.rating == 2
    assert session.rating_comment == "很好"


def test_close_twice_conflicts(api):
    client, _, _ = api
    sid = client.post("/sessions", json={}).json()["session_id"]
    assert client.post(f"/sessions/{sid}/close", json={}).status_code == 200
    r = client.post(f"/sessions/{sid}/close", json={})
    assert r.status_code == 409
    assert _error_code(r) == "session_already_closed"


@pytest.mark.parametrize("payload", [
    {"rating": {"score": 3}},
    {"rating": {"score": -3}},
    {"rating": {}},
    {"rating": {"comment": "缺 score"}},
])
def test_close_invalid_rating_rejected_and_session_stays_active(api, payload):
    client, _, pg = api
    sid = client.post("/sessions", json={}).json()["session_id"]
    r = client.post(f"/sessions/{sid}/close", json=payload)
    assert r.status_code == 400
    assert _error_code(r) == "invalid_rating"
    # 评分失败不执行关会话：驱动方可修正后重试（§3.6 执行序）
    assert pg.get_session(sid).status == "active"


def test_close_rating_non_integer_score_rejected_422(api):
    """改进 D.20：score 用 StrictInt 后 pydantic v2 不再把 true 收编为 1，
    解析层 422 invalid_request，会话仍 active（可修正后重试）。"""
    client, _, pg = api
    sid = client.post("/sessions", json={}).json()["session_id"]
    r = client.post(f"/sessions/{sid}/close", json={"rating": {"score": True}})
    assert r.status_code == 422
    assert _error_code(r) == "invalid_request"
    assert pg.get_session(sid).status == "active"


def test_close_rating_write_failure_keeps_session_active(api):
    client, _, pg = api
    sid = client.post("/sessions", json={}).json()["session_id"]

    original = pg.update_session_rating
    pg.update_session_rating = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("db down")
    )
    try:
        r = client.post(f"/sessions/{sid}/close", json={"rating": {"score": 1}})
    finally:
        pg.update_session_rating = original
    assert r.status_code == 500
    assert _error_code(r) == "rating_failed"
    assert pg.get_session(sid).status == "active"


def test_offline_run_completes_and_processes_closed_session(
    api, fake_llm, pg_available
):
    if not pg_available:
        pytest.skip("PostgreSQL not available")
    client, graph, pg = api
    sid = client.post("/sessions", json={}).json()["session_id"]
    client.post(f"/sessions/{sid}/message", json={"content": "测试输入"})
    client.post(f"/sessions/{sid}/close", json={})

    # 指定归因 target（改进 54：无 target 不写 evidence，但会话处理流程照走）
    assistant_id = pg.get_recent_dialogues(session_id=sid)[-1].id
    fake_llm.attribution_target_log_id = assistant_id

    r = client.post("/offline", json={})
    assert r.status_code == 200
    assert r.json() == {"status": "completed"}
    candidates = pg.list_closed_sessions_with_unprocessed()
    assert all(s.id != sid for s in candidates)
