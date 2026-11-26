"""通用运行环境装配层（chat-http-api 计划 v1.4/§8）。

graph.py 是通用对话引擎，本模块是通用运行环境装配：TUI（cli.chat）与
HTTP server 共用同一个 build_runtime() 入口，杜绝装配序列双写漂移。
本模块不承担任何交互职责；启动告警文案经 Runtime.startup_warnings 接驳
（TUI 逐字 rprint / server 记日志，§8.3 裁决）。
"""

from dataclasses import dataclass, field
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from typing import Callable, Optional

from mr_data.config import settings
from mr_data.db import PostgresStore
from mr_data.logging import get_logger
from mr_data.offline import AttributionEngine, OfflineScheduler
from mr_data.online import DialogueGraph

logger = get_logger("mr_data.runtime")

# 有界队列容量（改进 112）。队列满即同步降级执行（保证不丢），容量只影响
# 降级的频率，非关键路径，故不上配置项。
_TASK_QUEUE_MAXSIZE = 64


class _BackgroundTaskQueue:
    """单 worker 有界后台任务队列（改进 112：web 记忆沉淀异步执行器）。

    语义：
    - submit 永不阻塞调用方（响应关键路径）；队列满或已停止 → 同步内联
      执行（保证不丢），记 runtime.task_queue_fallback（details.reason 区分
      queue_full / closed）。
    - 任务约定「自身不抛」（生产任务闭包自带 try/except，如同步路径）；
      worker 仍兜底 try/except 防守护线程被单个坏任务杀死。
    - stop() 置 closed 标志后 join drain（timeout=5）：worker 在「closed 且
      队列空」时退出，不用哨兵——submit 与 stop 在同一把锁上检查/翻转
      closed，先过检查入队者必被 drain，消除提交-停止竞态。
    """

    def __init__(self, maxsize: int = _TASK_QUEUE_MAXSIZE):
        self._q: Queue = Queue(maxsize=maxsize)
        self._lock = Lock()
        self._closed = False
        self._started = False
        self._executed = 0
        self._thread: Optional[Thread] = None

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._thread = Thread(
                target=self._run, name="mr-data-web-memory-writer", daemon=True
            )
            self._thread.start()

    def submit(self, fn: Callable[[], None]) -> None:
        with self._lock:
            if self._closed:
                reason = "closed"
            else:
                try:
                    self._q.put_nowait(fn)
                    return
                except Full:
                    reason = "queue_full"
        # 锁外执行内联降级，避免持锁跑用户任务。
        logger.warning(
            "Background task queue unavailable, executing inline",
            extra={
                "event": "runtime.task_queue_fallback",
                "details": {"reason": reason},
            },
        )
        fn()

    def pending(self) -> int:
        return self._q.qsize()

    def _run(self) -> None:
        while True:
            try:
                fn = self._q.get(timeout=0.5)
            except Empty:
                with self._lock:
                    if self._closed:
                        return
                continue
            try:
                fn()
            except Exception as exc:  # 防守护线程死亡；任务自身应已兜底
                logger.warning(
                    "Background task failed",
                    extra={
                        "event": "runtime.task_failed",
                        "details": {"error": str(exc)},
                    },
                )
            finally:
                self._executed += 1
                self._q.task_done()

    def stop(self, timeout: float = 5.0) -> None:
        logger.info(
            "Draining background task queue",
            extra={
                "event": "runtime.task_queue_draining",
                "details": {"pending": self._q.qsize()},
            },
        )
        with self._lock:
            self._closed = True
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        if thread is not None and thread.is_alive():
            logger.warning(
                "Background task queue stop timed out, abandoned remaining tasks",
                extra={
                    "event": "runtime.task_queue_stop_timeout",
                    "details": {"remaining": self._q.qsize()},
                },
            )
        else:
            logger.info(
                "Background task queue stopped",
                extra={
                    "event": "runtime.task_queue_drained",
                    "details": {"drained": self._executed},
                },
            )


@dataclass
class Runtime:
    """装配产物 + start/stop 生命周期（对应 TUI 的进入 try 前与 finally）。

    startup_warnings：装配期降级告警文案（cron 非法 / 调度器初始化失败），
    消费方式由调用方决定（TUI rprint / server 记结构化日志）。
    task_queue：web 记忆沉淀后台执行器（改进 112），stop 时先 drain 再停
    调度器；为 None 时（测试注入路径）graph 同步兜底。
    """

    graph: DialogueGraph
    pg: PostgresStore
    offline_engine: Optional[AttributionEngine]
    scheduler: Optional[OfflineScheduler]
    startup_warnings: list[str] = field(default_factory=list)
    task_queue: Optional[_BackgroundTaskQueue] = None

    def start(self) -> None:
        if self.task_queue is not None:
            self.task_queue.start()
        if self.scheduler is not None:
            self.scheduler.start()

    def stop(self) -> None:
        if self.task_queue is not None:
            self.task_queue.stop()
        if self.scheduler is not None:
            self.scheduler.stop()


def build_runtime(enable_web_search: Optional[bool] = None) -> Runtime:
    """装配运行环境（语义以 chat-http-api 计划 §8.1 第 1 条为准绳）。

    序列：_BackgroundTaskQueue → DialogueGraph(enable_web_search=<flag>,
    background_runner=queue.submit)（改进 112：响应关键路径外的 web 沉淀
    提交后台执行，队列满/已停同步降级）→ PostgresStore() + init_schema() +
    seed() → AttributionEngine（复用 graph 的 store/llm，避免重复加载
    embedding 模型）→ OfflineScheduler.validate()。
    调度器降级语义：cron 非法或初始化失败 → scheduler=None，只告警不阻断。
    """
    task_queue = _BackgroundTaskQueue()
    graph = DialogueGraph(
        enable_web_search=enable_web_search, background_runner=task_queue.submit
    )
    pg = PostgresStore()
    pg.init_schema()
    pg.seed()

    offline_engine: Optional[AttributionEngine] = None
    scheduler: Optional[OfflineScheduler] = None
    startup_warnings: list[str] = []
    try:
        offline_engine = AttributionEngine(
            pg_store=graph.pg, chroma_store=graph.chroma, llm=graph.llm
        )
    except Exception as exc:
        logger.warning(
            "Failed to construct offline attribution engine",
            extra={
                "event": "offline.engine_init_failed",
                "details": {"error": repr(exc)},
            },
        )
        offline_engine = None
        scheduler = None
    if offline_engine is not None:
        try:
            scheduler = OfflineScheduler(offline_engine)
            scheduler.validate()
        except ValueError as exc:
            logger.warning(
                "Invalid offline schedule cron, scheduler disabled",
                extra={
                    "event": "offline.schedule_invalid_cron",
                    "details": {"error": str(exc)},
                },
            )
            startup_warnings.append(
                f"[yellow]离线归因定时调度的 cron 串非法（{settings.offline_schedule_cron!r}），"
                "定时调度未启用。[/yellow]"
            )
            scheduler = None
        except Exception as exc:
            # 注：此类故障今日 TUI 只记日志、不 rprint；为守 §8.1「TUI 可见行为
            # 逐字不变」，此处维持原样——server 侧可经 offline.schedule_init_failed
            # 结构化日志事件拿到同一信息，不进 startup_warnings。
            logger.warning(
                "Failed to initialize offline scheduler, scheduler disabled",
                extra={
                    "event": "offline.schedule_init_failed",
                    "details": {"error": repr(exc)},
                },
            )
            scheduler = None
    return Runtime(
        graph=graph,
        pg=pg,
        offline_engine=offline_engine,
        scheduler=scheduler,
        startup_warnings=startup_warnings,
        task_queue=task_queue,
    )
