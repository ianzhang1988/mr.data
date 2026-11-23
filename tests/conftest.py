import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path

# Disable web search in tests to avoid external network calls. 强制赋值而非
# setdefault：外部传入的同名变量不应穿透进测试（审计 §2-a）。
os.environ["MR_DATA_ENABLE_WEB_SEARCH"] = "false"

# Skip live web page extraction in tests: fake search results already include page_content.
os.environ["MR_DATA_WEB_EXTRACT_MAX_PAGES"] = "0"

# Block .env file penetration (audit §2-c): mr_data.config instantiates settings
# at import time, and conftest runs before any mr_data import.
os.environ["MR_DATA_DISABLE_ENV_FILE"] = "1"

import pytest

from mr_data.config import settings
from mr_data.db import PostgresStore, PgEmbedManager, ChromaStore
from mr_data.llm import LLMClient
from mr_data.logging import reset_loggers


class FakeLLMClient(LLMClient):
    """LLM client that returns deterministic responses for tests.

    应答分派契约（H-1 核验结论，改 prompt / 模型类名时先读这里）：

    - structured_chat() 按 ``response_format.__name__`` 分派（ThinkDecision /
      DimensionSelection / AttributionResult / AssistantReply /
      WebDocExtraction / MemoryRelevanceFilterResult / DimensionDedupResult）。
      锚是 mr_data.models 的模型类名——src 全部功能 LLM 调用点
      （graph.py 的 think/select/assemble/filter、attribution.py、
      web_filter.py）都走 chat_structured/structured_chat，改 prompt 文案
      不会改测试路由；改模型类名则需同步本分派与各测试的 monkeypatch。
    - chat() 的 system_prompt 子串分支（"性格维度选择助手" /
      "检索查询"+"内心独白" / "判断以下网络资料" / "你是对话归因分析器"）
      是历史遗留：当前 src 只有 prompt_assembly._compress_text 调
      llm.chat()（落在默认分支 "这是一个测试回复。"），四个子串分支现无
      src 调用方；chat_with_messages 以空 system_prompt 委托 chat()，同样
      只命中默认分支（graph.py 纯文本兜底路径依赖此默认值，勿改）。
      若未来新增 chat() 调用方或复用这些子串，需先回来补齐显式应答槽。

    attribution_target_log_id 契约（隐藏可变通道，使用约束）：
    改进 54 移除了 target 的 fallback——需要 evidence/vector_refs 落库的
    归因测试，必须在插入对话后把它设为实际的 assistant 日志 id（否则
    归因无 target）；FakeLLM 产出的 AttributionResult 应答的
    target_dialogue_log_id 一律取该值，None 时 target 为 None。
    它模拟的是「LLM 从 transcript 中选出 target」这一外部决策，不是
    prompt 内容；改 AttributedDelta.target_dialogue_log_id 语义时需同步。
    """

    def __init__(self):
        super().__init__(base_url="http://fake", api_key="fake", model="fake")
        self.attribution_target_log_id = None

    def chat(self, system_prompt: str, user_prompt: str, temperature: float = 0.7) -> str:
        if "性格维度选择助手" in system_prompt:
            return '{"dimension_ids": [1]}'
        if "检索查询" in system_prompt and "内心独白" in system_prompt:
            return "检索查询：用户查询改写 内心独白：这是一个测试内心独白"
        if "判断以下网络资料" in system_prompt:
            return "yes"
        if "你是对话归因分析器" in system_prompt:
            return json.dumps({
                "deltas": [
                    {
                        "dimension_id": 1,
                        "delta_success": 1,
                        "delta_failure": 0,
                        "reason": "测试归因原因",
                        "evidence_snippets": ["user: 测试输入\nassistant: 测试回复"],
                        "relation_to_personality": "体现",
                        "target_dialogue_log_id": self.attribution_target_log_id,
                    }
                ]
            })
        return "这是一个测试回复。"

    def chat_with_messages(self, messages: list[dict], temperature: float = 0.7) -> str:
        joined = "\n".join(m.get("content", "") for m in messages)
        return self.chat("", joined, temperature)

    def structured_chat(self, messages: list[dict], response_format, temperature=0.2):
        name = response_format.__name__
        if name == "ThinkDecision":
            return {
                "inner_monologue": "这是一个测试内心独白",
                "personality_query": "测试性格查询",
                "memory_query": "测试记忆查询",
                "needs_web_search": False,
                "search_query": "测试搜索查询",
            }
        if name == "DimensionSelection":
            return {"dimension_ids": [1]}
        if name == "AttributionResult":
            return {
                "deltas": [
                    {
                        "dimension_id": 1,
                        "delta_success": 1,
                        "delta_failure": 0,
                        "reason": "测试归因原因",
                        "evidence_snippets": ["user: 测试输入\nassistant: 测试回复"],
                        "relation_to_personality": "体现",
                        "target_dialogue_log_id": self.attribution_target_log_id,
                    }
                ]
            }
        if name == "AssistantReply":
            return {
                "text": "这是一个测试回复。",
                "blocks": [
                    {"text": "这是一个测试回复。", "references": []}
                ],
            }
        if name == "WebDocExtraction":
            # Empty extraction keeps the original document.
            return {"is_relevant": True, "extracted_text": ""}
        if name == "MemoryRelevanceFilterResult":
            # Returning empty results causes the node to fall back to keeping all docs.
            return {"results": []}
        if name == "DimensionDedupResult":
            # Empty matches means: no duplicate found, allow creating new dimensions.
            return {"matches": []}
        return {"deltas": []}


class DedupFakeLLM(FakeLLMClient):
    """可控返回归因结果与去重判断的 FakeLLM。"""

    def __init__(self, deltas, dedup_response=None, dedup_raises=False):
        super().__init__()
        self._deltas = deltas
        self._dedup_response = dedup_response if dedup_response is not None else {"matches": []}
        self._dedup_raises = dedup_raises
        self.dedup_calls = 0

    def structured_chat(self, messages, response_format, temperature=0.2):
        name = response_format.__name__
        if name == "AttributionResult":
            return {"deltas": self._deltas}
        if name == "DimensionDedupResult":
            self.dedup_calls += 1
            if self._dedup_raises:
                raise RuntimeError("dedup llm failed")
            return self._dedup_response
        return super().structured_chat(messages, response_format, temperature)


class FakeEmbedding:
    """Deterministic embedding function that avoids downloading heavy models."""

    def __init__(self, dim: int = 8):
        self._dim = dim

    def __call__(self, input: list[str]) -> list[list[float]]:
        return [self._encode(text) for text in input]

    def _encode(self, text: str) -> list[float]:
        digest = hashlib.md5(text.encode("utf-8")).digest()
        return [float(b) / 255.0 for b in digest[: self._dim]]

    @property
    def dim(self) -> int:
        return self._dim


@pytest.fixture
def fake_llm():
    return FakeLLMClient()


@pytest.fixture
def fake_embedding():
    return FakeEmbedding(dim=8)


@pytest.fixture(scope="session")
def _chroma_base():
    """进程级共享的 ChromaStore。chromadb EphemeralClient 本就是进程级单例
    （src 注释自述 SharedSystemClient），但 __init__ 的 drop+create 两集合
    每测试 ~0.39s；改为 session 级建一次、每测试只清空文档（实测 ~8ms）。
    隔离语义不变：测试可见状态=文档+metadata，清空 == 重建；embedding 由
    ChromaStore 显式传入（集合上绑定的 fn 无关），索引内部细节持久不影响。
    注意：ephemeral 集合名（personality/memories）进程内共享，测试中自建
    ChromaStore(ephemeral=True)（如 test_embeddings）会重建同名集合，
    fixture 每次先清空，隔离仍成立。"""
    return ChromaStore(
        ephemeral=True,
        personality_embedding_fn=FakeEmbedding(dim=8),
        memory_embedding_fn=FakeEmbedding(dim=8),
    )


@pytest.fixture
def chroma_store(_chroma_base):
    """共享 store 的清空视图：每测试删除两集合全部文档，等价于 fresh store。"""
    for name in ("personality", "memories"):
        col = _chroma_base._client.get_collection(name)
        ids = col.get()["ids"]
        if ids:
            col.delete(ids=ids)
    return _chroma_base


@pytest.fixture(scope="session")
def pgembed_server():
    """Start a reusable embedded PG server for the test session when needed.

    The cluster lives in a fixed temp-dir location so the one-time initdb
    cost (~11-15s) is paid only when the cluster is missing or the schema
    fingerprint changed. reset_pg_state wipes business tables before each
    test, so reusing the cluster carries no data-isolation risk.
    """
    external_dsn = os.environ.get("MR_DATA_POSTGRES_DSN")
    if external_dsn:
        # 外部 DSN 防护（审计 §4-1）：reset_pg_state 会对业务表做
        # TRUNCATE ... CASCADE，未显式允许时必须 fail，禁止静默操作真实库。
        if os.environ.get("MR_DATA_ALLOW_EXTERNAL_PG") != "1":
            pytest.fail(
                "MR_DATA_POSTGRES_DSN is set, but the test suite TRUNCATEs "
                "business tables. Set MR_DATA_ALLOW_EXTERNAL_PG=1 to confirm "
                "the external database is disposable, or unset the DSN to use "
                "the embedded test cluster."
            )
        # Explicitly allowed external DSN; no need to start embedded PG.
        yield None
        return

    from mr_data.db.postgres import SCHEMA_SQL

    fingerprint = hashlib.sha256(SCHEMA_SQL.encode("utf-8")).hexdigest()
    data_dir = Path(tempfile.gettempdir()) / f"mr-data-pgembed-test-{os.getuid()}"
    marker = data_dir / ".schema_fingerprint"

    def _start():
        # Drop the singleton cache entry so a retry gets a fresh manager.
        PgEmbedManager._instances.pop(str(data_dir.resolve()), None)
        manager = PgEmbedManager(data_dir=data_dir)
        return manager, manager.start()

    stale_schema = not marker.exists() or marker.read_text().strip() != fingerprint
    if stale_schema and data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        manager, dsn = _start()
    except Exception:
        # Stale postmaster lock or corrupted cluster: wipe and retry once.
        shutil.rmtree(data_dir, ignore_errors=True)
        data_dir.mkdir(parents=True, exist_ok=True)
        manager, dsn = _start()
    marker.write_text(fingerprint)

    os.environ["MR_DATA_POSTGRES_DSN"] = dsn
    yield manager
    manager.stop()  # keep the cluster on disk for the next run
    # 还原 session 级环境变量（审计 §2-e），避免泄漏给同进程的其他逻辑。
    os.environ.pop("MR_DATA_POSTGRES_DSN", None)


@pytest.fixture(scope="session")
def pg_available(pgembed_server):
    """Returns True if PostgreSQL is reachable.

    统一的 pgembed 可用性守卫（审计 §4-9）：pgembed 未安装时在此 skip，
    测试体内不再需要逐处 `pytest.importorskip("pgembed")` 样板。
    """
    pytest.importorskip("pgembed", reason="pgembed not installed")
    dsn = os.environ.get("MR_DATA_POSTGRES_DSN")
    if not dsn and pgembed_server is not None:
        dsn = pgembed_server.get_dsn()
    if not dsn:
        return False
    try:
        store = PostgresStore(dsn=dsn)
        with store._cursor() as cur:
            cur.execute("SELECT 1")
        return True
    except Exception:
        return False


@pytest.fixture
def test_session_id():
    return f"test-{uuid.uuid4().hex[:8]}"


# All business tables managed by PostgresStore.init_schema (see db/postgres.py).
_PG_BUSINESS_TABLES = (
    "fixed_identity",
    "personality_dimensions",
    "sessions",
    "dialogue_logs",
    "dialogue_dimension_refs",
    "dialogue_vector_refs",
    "adjustment_logs",
    "user_identities",
)

# 双写守护（审计 §2-g）：TRUNCATE 清单必须与 SCHEMA_SQL 建表集合精确一致，
# 否则 reset_pg_state 会漏清（数据泄漏）或多清。tests/test_pg_schema_guard.py
# 有对应单测；此处 import 时再拦一道，让漂移在收集期即暴露。
from mr_data.db.postgres import SCHEMA_SQL as _SCHEMA_SQL  # noqa: E402

_SCHEMA_TABLES = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", _SCHEMA_SQL))
assert set(_PG_BUSINESS_TABLES) == _SCHEMA_TABLES, (
    f"_PG_BUSINESS_TABLES 与 SCHEMA_SQL 漂移: {_PG_BUSINESS_TABLES} vs {_SCHEMA_TABLES}"
)


@pytest.fixture(scope="session")
def _pg_schema_ready(pg_available):
    """Session 级一次性建表。SCHEMA_SQL 全部 IF NOT EXISTS，幂等；
    每测试重放 DDL 是纯浪费（~90ms × 百余测试）。PG 不可用（含 pgembed
    未安装，见 pg_available）时 skip。"""
    if not pg_available:
        pytest.skip("PostgreSQL not available")
    PostgresStore().init_schema()


@pytest.fixture
def reset_pg_state(_pg_schema_ready):
    """Reset the shared pgembed database to a clean seeded state before each test.

    PG tests share one session-scoped database; without this fixture mutations
    (dimension flags, user identities, unprocessed dialogues) leak across tests.
    Schema creation is session-scoped (see _pg_schema_ready); here only data resets.
    """
    store = PostgresStore()
    with store._cursor(commit=True) as cur:
        cur.execute(
            f"TRUNCATE {', '.join(_PG_BUSINESS_TABLES)} RESTART IDENTITY CASCADE"
        )
    store.seed()


@pytest.fixture
def pg(reset_pg_state):
    """共享 pgembed 连接的 store；reset_pg_state 已保证逐测试 TRUNCATE+seed。"""
    return PostgresStore()


TEST_PERSONALITY_FILE = Path(__file__).parent / "fixtures" / "test_personality.json"


@pytest.fixture(scope="session", autouse=True)
def _test_personality_pack_for_seed():
    """seed() 的默认人格文件重定向到测试固定 fixture（审计 §2-d）：
    测试不再依赖仓库可变的 data/personalities/data.json，维度数/id/core
    分布锚定在 tests/fixtures/test_personality.json 上。按解析路径缓存
    省每测试 ~40ms；显式传 path 的调用仍加载各自文件。"""
    from mr_data.db import postgres as _postgres

    original = _postgres.load_personality_pack
    cache: dict = {}

    def cached(path=None):
        key = str(path or TEST_PERSONALITY_FILE)
        if key not in cache:
            cache[key] = original(key)
        return cache[key]

    _postgres.load_personality_pack = cached
    yield
    _postgres.load_personality_pack = original


@pytest.fixture
def temp_log_dir(tmp_path, monkeypatch):
    """Provide a temporary log directory and reset logger cache."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)  # autouse _isolate_logs 可能已建同目录
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    reset_loggers()
    yield str(log_dir)
    reset_loggers()


@pytest.fixture(autouse=True)
def _isolate_logs(tmp_path, monkeypatch):
    """把所有测试的日志重定向到 per-test tmp 目录（审计 §2-f 补强）。

    get_logger 是惰性配置：不经 temp_log_dir 的测试路径（含 reset_pg_state
    的 seed 日志、调度器/CLI 用例）原本会直写真实的 logs/mr-data.log。
    autouse 保证这些路径同样进 tmp，真实日志文件零写入。temp_log_dir
    在其后叠加，行为不变。autouse 先于普通 fixture 实例化，故 seed 日志
    也被覆盖。"""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    reset_loggers()
    yield
    reset_loggers()


def open_log_propagation(caplog, monkeypatch, logger_name="mr_data.online"):
    """临时打开项目 logger 的传播，让 caplog 能捕获其记录。

    项目 logger 由 get_logger 配置为 propagate=False（日志只进 JSONL 文件），
    caplog 挂在 root 上，不打开传播捕获不到。
    """
    monkeypatch.setattr(logging.getLogger(logger_name), "propagate", True)
    caplog.set_level(logging.INFO, logger=logger_name)


def capture_events(caplog, event: str):
    """按 event 过滤 caplog 记录并按对象身份去重。

    同一 record 可能被 root 上的多个 pytest handler 重复收集，
    去重后才是真实的发射次数。
    """
    records = []
    for r in caplog.records:
        if getattr(r, "event", None) == event and r not in records:
            records.append(r)
    return records
