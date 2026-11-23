import hashlib
import os

import pytest

import fastembed

from mr_data.db import ChromaStore
from mr_data.embeddings import JinaEmbedding
from mr_data.models import PersonalityEvent


class _FakeVector:
    def __init__(self, values: list[float]):
        self._values = values

    def __getitem__(self, item):
        return _FakeVector(self._values[item])

    def tolist(self):
        return list(self._values)


class _FakeTextEmbedding:
    def __init__(self, *, output_dim: int = 8, **kwargs):
        self._output_dim = output_dim

    def embed(self, texts: list[str]):
        for _ in texts:
            yield _FakeVector([float(i) for i in range(self._output_dim)])


@pytest.fixture
def fake_fastembed(monkeypatch):
    monkeypatch.setattr(fastembed, "TextEmbedding", _FakeTextEmbedding)


def test_jina_returns_full_model_output(fake_fastembed):
    # Jina v2 output is used as-is: no matryoshka truncation.
    embedding = JinaEmbedding()
    result = embedding(["test"])
    assert len(result) == 1
    # _FakeTextEmbedding default output_dim is 8, so the full 8 dims are returned.
    assert len(result[0]) == 8
    assert result[0] == [float(i) for i in range(8)]


class _RecordingEmbedding:
    """Records the raw text inputs passed to it and returns deterministic vectors."""

    def __init__(self, dim: int = 8):
        self._dim = dim
        self.recorded: list[str] = []

    def __call__(self, input: list[str]) -> list[list[float]]:
        self.recorded.extend(input)
        return [self._encode(text) for text in input]

    def _encode(self, text: str) -> list[float]:
        digest = hashlib.md5(text.encode("utf-8")).digest()
        return [float(b) / 255.0 for b in digest[: self._dim]]

    @property
    def dim(self) -> int:
        return self._dim


@pytest.fixture(scope="module")
def _no_prefix_store_base():
    """模块级共享 ephemeral store（省 4 次 EphemeralClient 集合重建）。

    EphemeralClient 是进程级单例；参照 conftest chroma_store 的做法：基座
    只建一次，每用例清空两集合并由用例把本次 recorder 注入对应 fn 槽。
    """
    return ChromaStore(
        ephemeral=True,
        personality_embedding_fn=_RecordingEmbedding(dim=8),
        memory_embedding_fn=_RecordingEmbedding(dim=8),
    )


@pytest.fixture
def no_prefix_store(_no_prefix_store_base):
    """共享基座的清空视图：删除两集合全部文档，等价于 fresh store。"""
    for name in ("personality", "memories"):
        col = _no_prefix_store_base._client.get_collection(name)
        ids = col.get()["ids"]
        if ids:
            col.delete(ids=ids)
    return _no_prefix_store_base


@pytest.mark.parametrize("kind", [
    "personality_document", "personality_query", "memory_query", "memory_document",
])
def test_embeddings_no_prefix_on_add_and_query(kind, no_prefix_store):
    """Jina v2 requires no prefix: 原始文本原样进嵌入，集合间互不串前缀。"""
    recorder = _RecordingEmbedding(dim=8)
    other = _RecordingEmbedding(dim=8)
    is_personality = kind.startswith("personality")
    # 共享基座复用：按本次 kind 把 recorder 注入对应集合的 fn 槽，另一槽用
    # 无关 recorder 证明两集合互不串前缀。
    store = no_prefix_store
    store._personality_embedding_fn = recorder if is_personality else other
    store._memory_embedding_fn = recorder if not is_personality else other
    # 预探测并清空记录：X-4 后属性访问会惰性探测新注入 fn 的输出维度，
    # 探测样本不应混入本用例的 raw-text 断言。
    store._probe_dim(store._personality_embedding_fn)
    store._probe_dim(store._memory_embedding_fn)
    recorder.recorded.clear()
    other.recorded.clear()
    if kind == "personality_document":
        event = PersonalityEvent(
            content="测试台词",
            context="测试场景",
            dimension_ids=[1],
            source_type="line",
        )
        doc_id = store.add_personality_event(event)
        assert recorder.recorded == ["测试场景"]
        assert store.personality.get(ids=[doc_id])["documents"] == ["测试场景"]
    elif kind == "personality_query":
        # Seed a doc so the query has something to retrieve.
        store.add_personality_event(
            PersonalityEvent(content="测试台词", dimension_ids=[1], source_type="line")
        )
        recorder.recorded.clear()
        store.query_personality("测试查询")
        assert recorder.recorded == ["测试查询"]
    elif kind == "memory_query":
        store.add_memory("s1", "用户：你好")
        recorder.recorded.clear()
        store.query_memories("你好", session_id="s1")
        assert recorder.recorded == ["你好"]
    else:  # memory_document
        store.add_memory("s1", "用户：你好")
        assert recorder.recorded == ["用户：你好"]


@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("MR_DATA_RUN_SLOW") != "1",
    reason="Requires downloading the Jina model; set MR_DATA_RUN_SLOW=1",
)
def test_real_embedding_dimensions(tmp_path):
    store = ChromaStore(persist_dir=str(tmp_path / "chroma"))
    event = PersonalityEvent(content="测试", dimension_ids=[1], source_type="line")
    store.add_personality_event(event)
    store.add_memory("s1", "测试记忆")

    personality_meta = store.personality.metadata or {}
    memories_meta = store.memories.metadata or {}
    assert personality_meta.get("embedding_dim") == 768
    assert memories_meta.get("embedding_dim") == 768
    assert personality_meta.get("embedding_model") == "jinaai/jina-embeddings-v2-base-zh"
    assert memories_meta.get("embedding_model") == "jinaai/jina-embeddings-v2-base-zh"


def test_fingerprint_records_probed_actual_dim():
    """X-4 修复（改进 110）：schema 指纹的维度腿取 embedding fn 实际输出维度
    （启动探针实测），不再依赖已删除的 embedding_dim 声明配置——模型输出
    漂移会真实触发 recreate 守卫。"""
    store = ChromaStore(
        ephemeral=True,
        personality_embedding_fn=_RecordingEmbedding(dim=8),
        memory_embedding_fn=_RecordingEmbedding(dim=8),
    )
    event = PersonalityEvent(
        content="测试台词", context="测试场景", dimension_ids=[1], source_type="line"
    )
    doc_id = store.add_personality_event(event)

    # 指纹记录实测维度 8（原盲过行为记声明值 4）
    assert store.personality.metadata["embedding_dim"] == 8
    # 实际落库向量保持模型输出维度，未被截断或报错
    stored = store.personality.get(ids=[doc_id], include=["embeddings"])
    assert len(stored["embeddings"][0]) == 8


def test_fingerprint_probes_each_collection_fn_separately():
    """两个集合可注入不同 fn：各自按自己的 fn 探测维度入指纹。"""
    store = ChromaStore(
        ephemeral=True,
        personality_embedding_fn=_RecordingEmbedding(dim=8),
        memory_embedding_fn=_RecordingEmbedding(dim=4),
    )
    store.add_personality_event(
        PersonalityEvent(content="测试台词", dimension_ids=[1], source_type="line")
    )
    store.add_memory("s1", "测试记忆")
    assert store.personality.metadata["embedding_dim"] == 8
    assert store.memories.metadata["embedding_dim"] == 4


def test_dim_probe_emits_log_event(caplog, monkeypatch):
    """探测实际维度时发射 chroma.embedding_dim_probed 事件（拍板要求，锁定不被静默改名/删除）。"""
    from conftest import capture_events, open_log_propagation

    open_log_propagation(caplog, monkeypatch, "mr_data.chroma")
    fn = _RecordingEmbedding(dim=8)
    ChromaStore(
        ephemeral=True,
        personality_embedding_fn=fn,
        memory_embedding_fn=fn,
    )
    probed = capture_events(caplog, "chroma.embedding_dim_probed")
    # 两个槽同一 fn 实例只探一次
    assert len(probed) == 1
    assert probed[0].details["dim"] == 8
    assert "model" in probed[0].details
