"""PgEmbedManager 生命周期测试（T-13，对齐 test_pgembed_atexit.py 的 fake `_server` 注入形态）。

覆盖：
- start 幂等：同实例两次 start 返回同一 dsn，不重复 init（pgembed.get_server 只调一次）；
- stop 容错：cleanup 抛异常不穿透，记 db.pgembed_stop_failed，状态（_server/_dsn）仍被清空；
- restart 周期：stop 后可再次 start（重新 get_server），新旧句柄互不串扰。
"""

import logging

import pytest

import pgembed

from mr_data.db.pgembed_manager import PgEmbedManager


class _FakeServer:
    """Stand-in for pgembed.PostgresServer：只记录调用，不启真实进程。"""

    def __init__(self, dsn: str = "postgresql://fake/pgembed-lifecycle", fail_cleanup: bool = False):
        self._dsn = dsn
        self._fail_cleanup = fail_cleanup
        self.cleanup_calls = 0

    def get_uri(self) -> str:
        return self._dsn

    def cleanup(self) -> None:
        self.cleanup_calls += 1
        if self._fail_cleanup:
            raise RuntimeError("cleanup boom")


@pytest.fixture
def manager(tmp_path, monkeypatch):
    """隔离的 manager 实例：唯一 data_dir + fake get_server，结束后清出缓存。"""
    servers: list[_FakeServer] = []

    def _fake_get_server(data_dir):
        server = _FakeServer()
        servers.append(server)
        return server

    monkeypatch.setattr(pgembed, "get_server", _fake_get_server)

    mgr = PgEmbedManager(data_dir=str(tmp_path / "pg"))
    yield mgr, servers
    PgEmbedManager._instances.pop(str(mgr.data_dir), None)


def test_start_is_idempotent_same_dsn_no_reinit(manager):
    """T-13：两次 start 返回同一 dsn，底层 get_server/init 只发生一次。"""
    mgr, servers = manager

    dsn_first = mgr.start()
    dsn_second = mgr.start()

    assert dsn_first == dsn_second
    assert len(servers) == 1
    assert mgr.get_dsn() == dsn_first


def test_start_returns_cached_instance_per_data_dir(tmp_path):
    """同 data_dir 的两次构造返回同一缓存实例（__new__ 缓存），start 句柄唯一。"""
    data_dir = str(tmp_path / "shared")
    a = PgEmbedManager(data_dir=data_dir)
    b = PgEmbedManager(data_dir=data_dir)
    assert a is b
    PgEmbedManager._instances.pop(str(a.data_dir), None)


def test_stop_swallows_cleanup_failure_and_clears_state(manager, caplog, monkeypatch):
    """T-13：stop 阶段 cleanup 抛错不穿透——记 db.pgembed_stop_failed，
    且 _server/_dsn 仍被清空（stop 幂等，不残留半停状态）。"""
    from conftest import capture_events, open_log_propagation

    mgr, servers = manager
    mgr.start()
    servers[0]._fail_cleanup = True

    open_log_propagation(caplog, monkeypatch, "mr_data.pgembed")
    caplog.set_level(logging.WARNING, logger="mr_data.pgembed")
    mgr.stop()  # 不得抛出

    assert mgr._server is None
    assert mgr._dsn is None
    failed = capture_events(caplog, "db.pgembed_stop_failed")
    assert len(failed) == 1
    assert "cleanup boom" in failed[0].details["error"]


def test_restart_cycle_after_stop(manager):
    """T-13：stop 后可再 start——重新 get_server，返回新 dsn 句柄。"""
    mgr, servers = manager

    dsn_first = mgr.start()
    mgr.stop()
    assert mgr._server is None and mgr._dsn is None

    dsn_second = mgr.start()
    assert len(servers) == 2  # restart 重新初始化
    assert dsn_second == dsn_first  # fake get_uri 恒定；关键是不复用已停句柄
    assert servers[1].cleanup_calls == 0
    mgr.stop()
    assert servers[1].cleanup_calls == 1
