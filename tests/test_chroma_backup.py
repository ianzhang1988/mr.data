"""chroma_recreate_on_mismatch 数据丢失防护测试。

覆盖：
- embedding 维度 mismatch 重建前自动导出 JSON 备份；
- restore_collection_backup 用新 embedding fn 重算向量并保真 metadata，重复执行全部跳过；
- 导出失败时阻止删除（fail-safe）；
- ephemeral 模式不导出。
"""

import json
import os
import shutil
import tempfile
from pathlib import Path

import chromadb
import pytest

from mr_data.config import settings
from mr_data.db import ChromaStore
from mr_data.db.chroma import event_doc_id
from mr_data.models import DialogueMemoryMetadata, PersonalityEvent

from conftest import FakeEmbedding

_BACKUP_ROOT = Path(tempfile.gettempdir()) / f"mr-data-chroma-backup-test-{os.getuid()}"


def _make_store(persist_dir: Path, dim: int) -> ChromaStore:
    return ChromaStore(
        persist_dir=str(persist_dir),
        personality_embedding_fn=FakeEmbedding(dim=dim),
        memory_embedding_fn=FakeEmbedding(dim=dim),
    )


def _seed_personality(store: ChromaStore, n: int = 3) -> list[str]:
    ids = []
    for i in range(n):
        event = PersonalityEvent(
            id=event_doc_id(i, 1, f"事件摘要{i}"),
            content=f"人格事件{i}",
            context=f"上下文{i}",
            speaker="assistant",
            dimension_ids=[1],
            source_type="event",
            source_id=str(i),
        )
        ids.append(store.add_personality_event(event))
    return ids


def _recreate_with_new_dim(monkeypatch, dim: int = 16) -> ChromaStore:
    # X-4 后指纹维度腿取 fn 实际输出：换不同 dim 的 fn 即触发 mismatch，
    # 不再依赖声明配置。
    monkeypatch.setattr(settings, "chroma_recreate_on_mismatch", True)
    return _make_store(_BACKUP_ROOT / "chroma", dim)


def _backup_files() -> list[Path]:
    return sorted((_BACKUP_ROOT / "chroma-backups").glob("*.json"))


@pytest.fixture(scope="session")
def _backup_store_base() -> ChromaStore:
    """进程级共享的持久化 ChromaStore（仿 conftest pgembed 共享集群）。

    持久化目录固定在 /tmp，跨运行复用，只付一次 PersistentClient 启动成本。
    注意：chromadb 客户端按 path 进程级缓存，绝不能 rmtree 数据目录本身。
    """
    return _make_store(_BACKUP_ROOT / "chroma", dim=8)


@pytest.fixture
def backup_store(_backup_store_base):
    """共享持久化目录的清空视图：每用例重置两集合并清空备份目录。

    上一用例可能以 dim=16 重建过集合，故删除后按基座 fn（dim=8）探测重建；
    备份文件名含秒级时间戳，不清理会跨用例碰撞。
    """
    for name in ("personality", "memories"):
        try:
            _backup_store_base._client.delete_collection(name)
        except Exception:
            pass
    _ = _backup_store_base.personality
    _ = _backup_store_base.memories
    backup_dir = _BACKUP_ROOT / "chroma-backups"
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    return _backup_store_base


# ---------------------------------------------------------------------------
# mismatch 导出
# ---------------------------------------------------------------------------


def test_mismatch_exports_backup_before_recreate(backup_store, monkeypatch):
    store = backup_store
    ids = _seed_personality(store)
    store.add_memory("s1", "记忆内容", memory_id="mem:1", metadata=DialogueMemoryMetadata(recall_count=2))
    assert store.personality.count() == 3

    # 新 dim 触发 mismatch → 自动备份并重建
    store2 = _recreate_with_new_dim(monkeypatch, dim=16)
    assert store2.personality.count() == 0
    assert store2.memories.count() == 0

    backups = _backup_files()
    assert len(backups) == 2  # personality + memories 各一份
    by_name = {json.loads(p.read_text(encoding="utf-8"))["collection"]: p for p in backups}
    assert set(by_name) == {"personality", "memories"}

    payload = json.loads(by_name["personality"].read_text(encoding="utf-8"))
    assert payload["count"] == 3
    assert payload["collection_metadata"]["embedding_dim"] == 8  # 备份记录的是旧集合的 metadata（X-4 后为 fn 实测维度）
    docs = {d["id"]: d for d in payload["documents"]}
    assert set(docs) == set(ids)
    for entry in docs.values():
        assert entry["document"] == entry["metadata"]["context"]
        assert entry["metadata"]["source_type"] == "event"

    mem_payload = json.loads(by_name["memories"].read_text(encoding="utf-8"))
    assert mem_payload["count"] == 1
    assert mem_payload["documents"][0]["metadata"]["recall_count"] == 2


def test_export_failure_blocks_deletion(backup_store, monkeypatch):
    store = backup_store
    _seed_personality(store)

    # 在契约接缝注入失败：export 抛错 → 调用方不得删除旧集合。
    # 契约见 ChromaStore._export_collection_backup docstring（生产代码中
    # RuntimeError 由该方法自身抛出，这里直接模拟同一行为）。
    def _failing_export(self, coll):
        raise RuntimeError(
            f"Failed to export backup for Chroma collection {coll.name!r}; "
            "refusing to delete the collection."
        )

    monkeypatch.setattr(ChromaStore, "_export_collection_backup", _failing_export)
    with pytest.raises(RuntimeError):
        _recreate_with_new_dim(monkeypatch, dim=16)

    # 集合未被删除，旧数据完好
    client = chromadb.PersistentClient(path=str(_BACKUP_ROOT / "chroma"))
    coll = client.get_collection("personality")
    assert coll.count() == 3


# ---------------------------------------------------------------------------
# 备份文件名唯一性（F-23：时间戳含毫秒，同进程连续导出不碰撞）
# ---------------------------------------------------------------------------


def test_backup_filenames_unique_within_same_process(backup_store):
    store = backup_store
    _seed_personality(store, n=1)
    p1 = store._export_collection_backup(store.personality)
    p2 = store._export_collection_backup(store.personality)
    assert p1.name != p2.name


# ---------------------------------------------------------------------------
# 恢复
# ---------------------------------------------------------------------------


def test_restore_backup_recomputes_embeddings_and_is_idempotent(backup_store, monkeypatch):
    store = backup_store
    ids = _seed_personality(store)
    old = store.personality.get(ids=ids, include=["documents", "metadatas"])

    store2 = _recreate_with_new_dim(monkeypatch, dim=16)
    backup = next(p for p in _backup_files() if p.name.startswith("personality-"))

    report = store2.restore_collection_backup(backup)
    assert report == {"collection": "personality", "restored": 3, "skipped": 0}
    assert store2.personality.count() == 3

    restored = store2.personality.get(ids=ids, include=["documents", "metadatas", "embeddings"])
    assert restored["ids"] == old["ids"]
    assert restored["documents"] == old["documents"]
    assert restored["metadatas"] == old["metadatas"]
    # embedding 用新 fn 重算，维度为新 dim
    assert all(len(emb) == 16 for emb in restored["embeddings"])

    # 重复执行：全部跳过，不翻倍
    report2 = store2.restore_collection_backup(backup)
    assert report2 == {"collection": "personality", "restored": 0, "skipped": 3}
    assert store2.personality.count() == 3


def test_restore_batches_embed_and_add(backup_store, monkeypatch):
    """改进 113 批量化：待恢复文档单次 embed 调用 + 单次 coll.add。

    逐条 add 每次 ~138ms 固定写事务成本（sqlite 落盘 + HNSW 持久化），
    2,642 条恢复从约 6 分钟降到约 9 秒。
    """
    store = backup_store
    _seed_personality(store, n=3)
    store2 = _recreate_with_new_dim(monkeypatch, dim=16)
    backup = next(p for p in _backup_files() if p.name.startswith("personality-"))

    counts = {"embed": 0, "add": 0}
    orig_fn = store2._personality_embedding_fn

    def counting_fn(texts):
        counts["embed"] += 1
        return orig_fn(texts)

    store2._personality_embedding_fn = counting_fn
    # _probe_dim 按 fn 身份（id）缓存：换包装函数会惰性补探测，
    # 预热缓存避免探针调用混入 embed 计数。
    store2._probed_dims[id(counting_fn)] = 16

    orig_add = chromadb.Collection.add

    def counting_add(self, **kwargs):
        counts["add"] += 1
        return orig_add(self, **kwargs)

    monkeypatch.setattr(chromadb.Collection, "add", counting_add)

    report = store2.restore_collection_backup(backup)
    assert report["restored"] == 3
    assert counts == {"embed": 1, "add": 1}

    # 二次执行全部跳过：embed/add 均不再调用
    report2 = store2.restore_collection_backup(backup)
    assert report2["restored"] == 0
    assert counts == {"embed": 1, "add": 1}


# ---------------------------------------------------------------------------
# ephemeral 模式不导出
# ---------------------------------------------------------------------------


def test_ephemeral_mode_skips_export(chroma_store, monkeypatch):
    monkeypatch.setattr(settings, "chroma_recreate_on_mismatch", True)
    _seed_personality(chroma_store)
    assert chroma_store.persist_dir is None
    # 直接触发 mismatch 分支（ephemeral 构造时已清空集合，故手动调用）
    chroma_store._ensure_collection("personality", dim=999, model_name="other-model")
    assert chroma_store.personality.count() == 0
    # 无 persist_dir → 不产出任何备份文件，也不报错
