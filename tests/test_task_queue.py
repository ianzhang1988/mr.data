"""_BackgroundTaskQueue 生命周期测试（改进 112）。

语义：submit 不阻塞；队列满/已停 → 同步内联 + runtime.task_queue_fallback；
stop() drain 全程日志（draining/drained，超时 stop_timeout）。
"""

import threading
import time

from mr_data.runtime import _BackgroundTaskQueue

from conftest import capture_events, open_log_propagation


def _blocking_task(entered: threading.Event, release: threading.Event):
    def _task():
        entered.set()
        release.wait(timeout=10)

    return _task


def test_queue_lifecycle_and_drain_logs(caplog, monkeypatch):
    open_log_propagation(caplog, monkeypatch, logger_name="mr_data.runtime")
    q = _BackgroundTaskQueue(maxsize=8)
    entered = threading.Event()
    release = threading.Event()
    done = []

    q.submit(_blocking_task(entered, release))
    q.submit(lambda: done.append("second"))
    q.start()
    assert entered.wait(timeout=5)
    # blocker 占住 worker，second 仍在队列 → stop 的 draining 日志 pending 确定。
    assert q.pending() == 1

    stopper = threading.Thread(target=q.stop)
    stopper.start()
    time.sleep(0.1)  # 让 stop 先记录 draining 日志（再放行 blocker 完成 drain）
    release.set()
    stopper.join(timeout=5)
    assert not stopper.is_alive()

    assert done == ["second"]
    draining = capture_events(caplog, "runtime.task_queue_draining")
    assert len(draining) == 1
    assert draining[0].details["pending"] == 1
    drained = capture_events(caplog, "runtime.task_queue_drained")
    assert len(drained) == 1
    assert drained[0].details["drained"] == 2


def test_queue_full_falls_back_inline(caplog, monkeypatch):
    open_log_propagation(caplog, monkeypatch, logger_name="mr_data.runtime")
    q = _BackgroundTaskQueue(maxsize=1)
    entered = threading.Event()
    release = threading.Event()
    done = []

    q.submit(_blocking_task(entered, release))
    q.start()
    assert entered.wait(timeout=5)
    q.submit(lambda: done.append("queued"))  # 填满缓冲
    inline_ran = []
    q.submit(lambda: inline_ran.append(True))  # 缓冲满 → 同步内联
    assert inline_ran == [True]

    fallback = capture_events(caplog, "runtime.task_queue_fallback")
    assert len(fallback) == 1
    assert fallback[0].details["reason"] == "queue_full"

    release.set()
    q.stop()
    assert done == ["queued"]


def test_submit_after_stop_runs_inline(caplog, monkeypatch):
    open_log_propagation(caplog, monkeypatch, logger_name="mr_data.runtime")
    q = _BackgroundTaskQueue(maxsize=4)
    q.start()
    q.stop()

    ran = []
    q.submit(lambda: ran.append(True))  # 已停 → 同步内联，任务不丢
    assert ran == [True]
    fallback = capture_events(caplog, "runtime.task_queue_fallback")
    assert len(fallback) == 1
    assert fallback[0].details["reason"] == "closed"


def test_stop_timeout_warns(caplog, monkeypatch):
    open_log_propagation(caplog, monkeypatch, logger_name="mr_data.runtime")
    q = _BackgroundTaskQueue(maxsize=4)
    entered = threading.Event()
    release = threading.Event()

    q.submit(_blocking_task(entered, release))
    q.start()
    assert entered.wait(timeout=5)

    q.stop(timeout=0.2)  # blocker 不放行 → 超时
    release.set()  # 收尾 daemon 线程（worker 退出：closed 且队列空）

    timeout_events = capture_events(caplog, "runtime.task_queue_stop_timeout")
    assert len(timeout_events) == 1
    assert timeout_events[0].details["remaining"] == 0
