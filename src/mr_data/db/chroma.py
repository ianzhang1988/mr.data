import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import chromadb
from pydantic import ValidationError

from mr_data.config import settings
from mr_data.embeddings import JinaEmbedding
from mr_data.logging import get_logger
from mr_data.models import (
    CollectionMetadata,
    DialogueMemoryMetadata,
    MemoryDoc,
    PersonalityDoc,
    PersonalityDocMetadata,
    PersonalityEvent,
    WebMemoryMetadata,
)

logger = get_logger("mr_data.chroma")


def _warn_if_over_budget(entry: str, text: str) -> None:
    """embedding 输入超字符启发式阈值时记 warning（不阻断）。

    阈值取 config.embedding_max_tokens×4（中英混合保守口径）。fastembed
    enable_truncation 保头截尾，超长会先丢 context 尾部的 DATA 台词——
    当前语料 max 389 token 零触发，纯防御遥测。
    """
    threshold = settings.embedding_max_tokens * 4
    char_count = len(text)
    if char_count > threshold:
        logger.warning(
            "Embedding input over character budget, will be truncated by the model",
            extra={
                "event": "chroma.embedding_input_over_budget",
                "details": {
                    "entry": entry,
                    "char_count": char_count,
                    "threshold": threshold,
                },
            },
        )


def _stable_doc_id(kind: str, *parts: str) -> str:
    """Derive a deterministic document id from the natural key parts of a write.

    All id derivation rules for Chroma writes live here so that idempotency
    semantics are defined in one place. Ids are prefixed by kind to avoid
    cross-type collisions (e.g. "evidence:<sha256>").
    """
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"{kind}:{digest}"


def evidence_doc_id(dialogue_log_id: Optional[int], dimension_id: int, snippet: str) -> str:
    """Stable id for an evidence snippet persisted to the personality collection."""
    return _stable_doc_id("evidence", str(dialogue_log_id), str(dimension_id), snippet)


def event_doc_id(dialogue_log_id: Optional[int], dimension_id: int, summary: str) -> str:
    """Stable id for an event summary persisted to the personality collection."""
    return _stable_doc_id("event", str(dialogue_log_id), str(dimension_id), summary)


def line_doc_id(speaker: Optional[str], content: str, context: Optional[str] = None) -> str:
    """Stable id for an ingested sample line persisted to the personality collection."""
    return _stable_doc_id("line", speaker or "assistant", content, context or "")


def dialogue_chunk_memory_id(
    session_id: str, first_dialogue_log_id, last_dialogue_log_id, content: str
) -> str:
    """Stable id for a dialogue chunk persisted to the memory collection."""
    return _stable_doc_id(
        "dialogue", session_id, str(first_dialogue_log_id), str(last_dialogue_log_id), content
    )


def web_chunk_base_id(content: str) -> str:
    """web 记忆分片的 base_id：内容寻址（正文哈希，URL 不参与身份）。

    同正文跨 URL 变体/跨源归并同 id——web 管道两类文档 URL 口径不一致
    （抓正文文档是跳转后 URL、透传 snippet 是原始搜索 URL），URL 混哈希会
    把同页内容分裂成不同 id。正文不变 → 片界稳定 → 同页重抓幂等回放、
    同 id 跳过保 recall_count 性质不变。已知代价：id 口径变更致历史库旧 id
    （含 URL 哈希）分片成孤儿，靠 prune_stale_memories 自然消亡。
    """
    return _stable_doc_id("web", content)


@dataclass
class EmbeddedMemoryItem:
    """一片已预嵌入的记忆，待 add_memories_embedded 批量写入。

    embedding 由调用方批量算好传入（改进 112：响应内一次 embed 调用），
    本层只做幂等过滤 + 单次 coll.add，不重复嵌入。
    """

    memory_id: str
    content: str
    embedding: list[float]
    metadata: Optional[DialogueMemoryMetadata | WebMemoryMetadata] = None


class ChromaStore:
    def __init__(
        self,
        persist_dir: Optional[str] = None,
        personality_embedding_fn: Optional = None,
        memory_embedding_fn: Optional = None,
        ephemeral: bool = False,
    ):
        if ephemeral:
            # In-memory mode (used by tests): no persistence directory involved.
            # chromadb EphemeralClient is a process-wide singleton (SharedSystemClient),
            # so drop leftover collections from previous instances to keep isolation.
            self.persist_dir = None
            self._client = chromadb.EphemeralClient()
            for name in ("personality", "memories"):
                try:
                    self._client.delete_collection(name)
                except Exception:
                    pass
        else:
            self.persist_dir = Path(persist_dir or settings.chroma_persist_dir)
            self.persist_dir.mkdir(parents=True, exist_ok=True)
            self._client = chromadb.PersistentClient(path=str(self.persist_dir))

        # Both collections share one embedding model; a single default instance
        # avoids loading the model twice.
        default_embedding_fn = None
        if personality_embedding_fn is None or memory_embedding_fn is None:
            default_embedding_fn = JinaEmbedding(
                model_name=settings.embedding_model,
                cache_dir=settings.embedding_cache_dir,
            )
        self._personality_embedding_fn = personality_embedding_fn or default_embedding_fn
        self._memory_embedding_fn = memory_embedding_fn or default_embedding_fn

        # X-4（改进 110）：schema 指纹的维度腿改用 embedding fn 实际输出维度——
        # embedding_dim 配置项已删除，声明值会与模型真实输出脱钩（fastembed
        # 不做截断），导致换模型漂移永远触发不了 recreate 守卫。启动时对初始
        # fn 探测一次；运行期注入/更换 fn（测试接缝）时 _probe_dim 惰性补探测。
        self._probed_dims: dict[int, int] = {}
        for fn in (self._personality_embedding_fn, self._memory_embedding_fn):
            self._probe_dim(fn)

        # Trigger collection initialization / migration checks.
        _ = self.personality
        _ = self.memories

    def _probe_dim(self, fn) -> int:
        """取 embedding fn 实际输出维度（按 fn 身份缓存），探测时记日志。"""
        key = id(fn)
        if key in self._probed_dims:
            return self._probed_dims[key]
        dim = len(fn(["embedding dimension probe"])[0])
        self._probed_dims[key] = dim
        logger.info(
            "Probed embedding output dimension",
            extra={
                "event": "chroma.embedding_dim_probed",
                "details": {
                    "model": getattr(fn, "model_name", type(fn).__name__),
                    "dim": dim,
                },
            },
        )
        return dim

    def _export_collection_backup(self, coll) -> Optional[Path]:
        """Export a collection's documents/metadatas to a JSON backup before it is deleted.

        Embeddings are intentionally not exported: a recreate happens because the
        embedding model/dim changed, so old vectors are meaningless and embeddings
        are recomputed on restore. Ephemeral mode (no persist_dir) skips exporting.
        Any export failure raises RuntimeError so the caller will NOT delete the
        collection (fail-safe: losing the backup is worse than keeping old data).
        """
        if self.persist_dir is None:
            return None
        data = coll.get(include=["documents", "metadatas"])
        documents = [
            {"id": doc_id, "document": document, "metadata": metadata}
            for doc_id, document, metadata in zip(
                data.get("ids", []), data.get("documents", []), data.get("metadatas", [])
            )
        ]
        backup_dir = self.persist_dir.parent / "chroma-backups"
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        backup_path = backup_dir / f"{coll.name}-{timestamp}.json"
        payload = {
            "collection": coll.name,
            "collection_metadata": coll.metadata,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "count": len(documents),
            "documents": documents,
        }
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            raise RuntimeError(
                f"Failed to export backup for Chroma collection {coll.name!r} to {backup_path}; "
                "refusing to delete the collection."
            ) from exc
        logger.info(
            "Exported Chroma collection backup before recreate",
            extra={
                "event": "chroma.backup_exported",
                "details": {
                    "collection": coll.name,
                    "path": str(backup_path),
                    "count": len(documents),
                },
            },
        )
        return backup_path

    def _ensure_collection(self, name: str, dim: int, model_name: str):
        """dim 为启动时探测的 embedding fn 实际输出维度（见 __init__ 探针），
        非声明值——换模型/换 fn 导致实际维度漂移时与库内指纹不符即触发备份
        重建，修复 X-4 盲过。"""
        backup_path = None
        backup_count = 0
        try:
            coll = self._client.get_collection(name)
        except Exception:
            coll = None

        if coll is not None:
            meta = CollectionMetadata.model_validate(coll.metadata or {})
            existing_dim = meta.embedding_dim
            existing_model = meta.embedding_model
            if existing_dim is None or existing_dim != dim or existing_model != model_name:
                if settings.chroma_recreate_on_mismatch:
                    # Export a backup FIRST; if it fails, the RuntimeError propagates
                    # and delete_collection below is never reached.
                    backup_path = self._export_collection_backup(coll)
                    if backup_path is not None:
                        backup_count = coll.count()
                    logger.warning(
                        "Recreating Chroma collection due to embedding mismatch",
                        extra={
                            "event": "chroma.recreate",
                            "details": {
                                "collection": name,
                                "existing_dim": existing_dim,
                                "target_dim": dim,
                                "existing_model": existing_model,
                                "target_model": model_name,
                            },
                        },
                    )
                    self._client.delete_collection(name)
                    coll = None
                else:
                    raise RuntimeError(
                        f"Chroma collection {name!r} was created with a different embedding "
                        f"(dim={existing_dim}, model={existing_model}). "
                        "Set MR_DATA_CHROMA_RECREATE_ON_MISMATCH=true to recreate or delete the persist dir."
                    )

        if coll is None:
            coll = self._client.create_collection(
                name=name,
                metadata=CollectionMetadata(
                    embedding_dim=dim, embedding_model=model_name
                ).model_dump(by_alias=True, exclude_none=True),
            )
        if backup_path is not None:
            print(
                f"[Chroma] Collection '{name}' was recreated due to an embedding change. "
                f"Backed up {backup_count} document(s) to {backup_path}. "
                f"To restore into the new embedding space, run: mr-data chroma-restore {backup_path}"
            )
        return coll

    def restore_collection_backup(self, backup_path) -> dict:
        """Restore a JSON backup (see _export_collection_backup) into this store.

        Embeddings are recomputed with the currently configured embedding function.
        Documents are embedded exactly as stored (the embedding model requires
        no prefixes). Documents whose id already exists are skipped, so repeated
        restores never duplicate. Metadatas (recall_count/added_at etc.) are
        restored verbatim via collection.add.

        Returns a report dict: {"collection", "restored", "skipped"}.
        """
        backup_path = Path(backup_path)
        payload = json.loads(backup_path.read_text(encoding="utf-8"))
        name = payload["collection"]
        if name == "personality":
            coll = self.personality
            embedding_fn = self._personality_embedding_fn
        elif name == "memories":
            coll = self.memories
            embedding_fn = self._memory_embedding_fn
        else:
            raise ValueError(f"Unknown Chroma collection {name!r} in backup {backup_path}")

        documents = payload.get("documents", [])
        existing_ids = set(coll.get(ids=[d["id"] for d in documents])["ids"]) if documents else set()
        skipped = sum(1 for entry in documents if entry["id"] in existing_ids)
        pending = [entry for entry in documents if entry["id"] not in existing_ids]
        if pending:
            # 批量化（改进 113）：逐条 add 每次 ~138ms 固定写事务成本（sqlite
            # 落盘 + HNSW 持久化），2,642 条恢复约 6 分钟 vs 批量约 9 秒。
            # 单次 embed + 单次 add；report 语义不变。
            embeddings = embedding_fn([entry["document"] for entry in pending])
            coll.add(
                ids=[entry["id"] for entry in pending],
                documents=[entry["document"] for entry in pending],
                embeddings=list(embeddings),
                metadatas=[entry["metadata"] or {} for entry in pending],
            )
        restored = len(pending)
        logger.info(
            "Restored Chroma collection backup",
            extra={
                "event": "chroma.backup_restored",
                "details": {
                    "collection": name,
                    "path": str(backup_path),
                    "restored": restored,
                    "skipped": skipped,
                },
            },
        )
        return {"collection": name, "restored": restored, "skipped": skipped}

    @property
    def personality(self):
        return self._ensure_collection(
            "personality",
            self._probe_dim(self._personality_embedding_fn),
            settings.embedding_model,
        )

    @property
    def memories(self):
        return self._ensure_collection(
            "memories",
            self._probe_dim(self._memory_embedding_fn),
            settings.embedding_model,
        )

    def add_personality_event(self, event: PersonalityEvent) -> str:
        """Add a personality event. When the caller provides a (stable) event id,
        an existing document with that id is left untouched and its id returned,
        so replays never create duplicates (see doc/database-design.md)."""
        doc_id = event.id or str(uuid.uuid4())
        if event.id and self.personality.get(ids=[doc_id])["ids"]:
            return doc_id
        # Embed the full context if available; otherwise fall back to the utterance.
        # Jina v2 requires no document prefix; the stored document is the raw text.
        embedding_text = event.context if event.context else event.content
        _warn_if_over_budget("add_personality_event", embedding_text)
        embedding = self._personality_embedding_fn([embedding_text])[0]
        self.personality.add(
            ids=[doc_id],
            documents=[embedding_text],
            embeddings=[embedding],
            metadatas=[PersonalityDocMetadata(
                utterance=event.content,
                context=event.context or "",
                speaker=event.speaker or "assistant",
                dimension_ids=event.dimension_ids,
                source_type=event.source_type,
                source_id=event.source_id or doc_id,
            ).to_chroma_metadata()],
        )
        return doc_id

    def delete_personality_events(self, doc_ids: list[str]) -> None:
        if not doc_ids:
            return
        self.personality.delete(ids=doc_ids)

    def get_personality_event_ids_by_dimension(self, dimension_id: int) -> list[str]:
        """Return all personality doc IDs whose metadata includes the given dimension."""
        # Chroma does not support substring matching on string metadata, so we
        # fetch ids/metadatas and filter locally. This is acceptable because the
        # personality collection is small and deactivation is infrequent.
        result = self.personality.get(include=["metadatas"])
        doc_ids = []
        for doc_id, metadata in zip(result["ids"], result["metadatas"]):
            dim_ids = PersonalityDocMetadata.from_chroma_metadata(metadata).dimension_ids
            if dimension_id in dim_ids:
                doc_ids.append(doc_id)
        return doc_ids

    def query_personality(self, query: str, top_k: int = 5) -> list[PersonalityDoc]:
        _warn_if_over_budget("query_personality", query)
        query_embedding = self._personality_embedding_fn([query])[0]
        result = self.personality.query(query_embeddings=[query_embedding], n_results=top_k)
        docs = []
        for i in range(len(result["ids"][0])):
            metadata = result["metadatas"][0][i]
            try:
                parsed = PersonalityDocMetadata.from_chroma_metadata(metadata)
            except ValidationError:
                # Tolerate dirty docs (e.g. a bad source_type restored verbatim
                # from a backup): skip the doc instead of failing the round.
                logger.warning(
                    "Skipped personality doc with invalid Chroma metadata",
                    extra={
                        "event": "retrieve.personality_doc_skipped",
                        "details": {"doc_id": result["ids"][0][i]},
                    },
                )
                continue
            # Return the agent utterance as page_content, while preserving the
            # full context in metadata for callers that need it.
            docs.append(
                PersonalityDoc(
                    id=result["ids"][0][i],
                    page_content=metadata.get("utterance", result["documents"][0][i]),
                    metadata=parsed,
                )
            )
        return docs

    def add_memory(
        self,
        session_id: str,
        content: str,
        memory_id: Optional[str] = None,
        metadata: Optional[DialogueMemoryMetadata | WebMemoryMetadata] = None,
    ) -> str:
        """Add a memory document. When the caller provides a (stable) memory_id,
        an existing document with that id is left untouched and its id returned,
        so replays never reset recall_count/added_at."""
        doc_id = memory_id or str(uuid.uuid4())
        if memory_id and self.memories.get(ids=[doc_id])["ids"]:
            return doc_id
        meta = {"session_id": session_id}
        if metadata:
            meta.update(metadata.model_dump(exclude_none=True))
        _warn_if_over_budget("add_memory", content)
        embedding = self._memory_embedding_fn([content])[0]
        self.memories.add(
            ids=[doc_id],
            documents=[content],
            embeddings=[embedding],
            metadatas=[meta],
        )
        return doc_id

    def embed_memory_texts(self, texts: list[str]) -> list[list[float]]:
        """批量嵌入入口（改进 112）：_memory_embedding_fn 的公开薄封装。

        供 graph 在响应内一次调用完成 web 沉淀分片的批量嵌入（后台任务只
        拿现成 embedding 做幂等写入，不再触碰 embedding 模型）。
        """
        return self._memory_embedding_fn(texts)

    def add_memories_embedded(
        self, session_id: str, items: list[EmbeddedMemoryItem]
    ) -> dict:
        """批量写入已预嵌入记忆片，幂等语义与 add_memory 对齐。

        一次 get 过滤已存在 id（同 add_memory：已存在则跳过，保留
        recall_count/added_at），剩余一次 coll.add。失败隔离粒度为
        「单次调用」（coll.add 原子），调用方按 doc 分组提交以保留
        文档级隔离。返回 {"added", "skipped"}。
        """
        if not items:
            return {"added": 0, "skipped": 0}
        existing = set(
            self.memories.get(ids=[it.memory_id for it in items])["ids"]
        )
        pending = [it for it in items if it.memory_id not in existing]
        if pending:
            self.memories.add(
                ids=[it.memory_id for it in pending],
                documents=[it.content for it in pending],
                embeddings=[it.embedding for it in pending],
                metadatas=[
                    {
                        "session_id": session_id,
                        **(
                            it.metadata.model_dump(exclude_none=True)
                            if it.metadata
                            else {}
                        ),
                    }
                    for it in pending
                ],
            )
        return {"added": len(pending), "skipped": len(items) - len(pending)}

    def upsert_memory(
        self,
        session_id: str,
        content: str,
        memory_id: str,
        metadata: Optional[DialogueMemoryMetadata | WebMemoryMetadata] = None,
    ) -> str:
        """Upsert a memory document. Use this when the caller already has a stable id."""
        meta = {"session_id": session_id}
        if metadata:
            meta.update(metadata.model_dump(exclude_none=True))
        _warn_if_over_budget("upsert_memory", content)
        embedding = self._memory_embedding_fn([content])[0]
        self.memories.upsert(
            ids=[memory_id],
            documents=[content],
            embeddings=[embedding],
            metadatas=[meta],
        )
        return memory_id

    def query_memories(
        self,
        query: str,
        session_id: Optional[str] = None,
        top_k: int = 5,
        max_distance: Optional[float] = None,
    ) -> list[MemoryDoc]:
        where = {"session_id": session_id} if session_id else None
        _warn_if_over_budget("query_memories", query)
        query_embedding = self._memory_embedding_fn([query])[0]
        result = self.memories.query(query_embeddings=[query_embedding], n_results=top_k, where=where)
        ids = result["ids"][0]
        documents = result["documents"][0]
        metadatas = result["metadatas"][0]
        if max_distance is not None:
            # 距离阈值闸：相关度不足的近邻不硬凑进上下文（方案 4a）。
            distances = result["distances"][0]
            kept = [
                (doc_id, doc, meta)
                for doc_id, doc, meta, dist in zip(ids, documents, metadatas, distances)
                if dist <= max_distance
            ]
            dropped = len(ids) - len(kept)
            if dropped:
                logger.info(
                    "Memory recall filtered by distance threshold",
                    extra={
                        "event": "retrieve.memory_distance_filtered",
                        "details": {
                            "kept": len(kept),
                            "dropped": dropped,
                            "max_distance": max_distance,
                        },
                    },
                )
            ids = [item[0] for item in kept]
            documents = [item[1] for item in kept]
            metadatas = [item[2] for item in kept]
        docs = []
        for i in range(len(ids)):
            docs.append(
                MemoryDoc(
                    id=ids[i],
                    page_content=documents[i],
                    metadata=self._memory_metadata_from_raw(metadatas[i]),
                )
            )
        return docs

    @staticmethod
    def _memory_metadata_from_raw(raw) -> DialogueMemoryMetadata | WebMemoryMetadata:
        """按 source_type 判别解析 memories 集合的裸 metadata（两种形态之一）。"""
        raw = raw or {}
        if raw.get("source_type") == "dialogue":
            return DialogueMemoryMetadata.model_validate(raw)
        return WebMemoryMetadata.model_validate(raw)

    def increment_memory_recall(self, doc_ids: list[str]) -> list[str]:
        """Increment recall_count and update last_recalled_at for dialogue memories.

        Chroma ``get(ids=[...])`` returns documents in storage order, not request
        order, so metadatas must be aligned with the returned ids (``found_ids``)
        rather than the requested ``unique_ids``. Requested ids that no longer
        exist are skipped with a warning instead of crashing the chat turn.
        """
        if not doc_ids:
            return []
        # Deduplicate while preserving order; Chroma update expects unique ids.
        unique_ids = list(dict.fromkeys(doc_ids))
        result = self.memories.get(ids=unique_ids, include=["metadatas"])
        now = datetime.now(timezone.utc).isoformat()
        found_ids: list[str] = []
        new_metadatas = []
        for found_id, metadata in zip(result.get("ids", []), result.get("metadatas", [])):
            if metadata is None:
                metadata = {}
            if metadata.get("source_type") == "dialogue":
                # 经模型读-改-写，落库 key 集与改进 49 锁定一致
                try:
                    count = int(metadata.get("recall_count", 0))
                except (TypeError, ValueError):
                    count = 0
                meta = DialogueMemoryMetadata.model_validate(
                    {**metadata, "recall_count": count}
                )
                meta.recall_count += 1
                meta.last_recalled_at = now
                new_metadatas.append(meta.model_dump(exclude_none=True))
            else:
                # 非 dialogue 记忆（web 资料）无 recall 字段语义，保留原裸 dict 容错路径
                count = metadata.get("recall_count", 0)
                try:
                    count = int(count) + 1
                except (TypeError, ValueError):
                    count = 1
                metadata["recall_count"] = count
                metadata["last_recalled_at"] = now
                new_metadatas.append(metadata)
            found_ids.append(found_id)
        missing_ids = [doc_id for doc_id in unique_ids if doc_id not in found_ids]
        if missing_ids:
            logger.warning(
                "Some memory ids were not found during recall increment, skipped",
                extra={
                    "event": "chroma.recall_increment_missing_ids",
                    "details": {"missing_ids": missing_ids},
                },
            )
        if new_metadatas:
            self.memories.update(ids=found_ids, metadatas=new_metadatas)
        return found_ids

    def prune_stale_memories(
        self, cutoff_days: int, min_recall_count: int
    ) -> int:
        """Remove memories (dialogue and web) older than cutoff_days and recalled fewer than min_recall_count times.

        时间基准：dialogue 取 last_recalled_at 回退 added_at；web 取
        last_recalled_at 回退 retrieved_at（recall 字段由 increment_memory_recall
        的裸 dict 路径写入，缺失按 0 计）。metadata 无法解析的条目跳过不删。
        """
        try:
            result = self.memories.get(include=["metadatas"])
        except Exception as exc:
            logger.warning(
                "Failed to fetch memories for pruning",
                extra={
                    "event": "chroma.prune_failed",
                    "details": {
                        "cutoff_days": cutoff_days,
                        "min_recall_count": min_recall_count,
                        "error": str(exc),
                    },
                },
            )
            return 0

        cutoff = datetime.now(timezone.utc) - timedelta(days=cutoff_days)
        ids_to_delete = []
        for doc_id, metadata in zip(result.get("ids", []), result.get("metadatas", [])):
            if metadata is None:
                continue
            try:
                count = int(metadata.get("recall_count", 0))
            except (TypeError, ValueError):
                count = 0
            if metadata.get("source_type") == "dialogue":
                try:
                    meta = DialogueMemoryMetadata.model_validate(
                        {**metadata, "recall_count": count}
                    )
                except ValidationError:
                    continue
                last_recalled = meta.last_recalled_at or meta.added_at
            else:
                # web 及未来其他形态：宽松取时间字段，缺失则跳过不删
                last_recalled = (
                    metadata.get("last_recalled_at") or metadata.get("retrieved_at") or ""
                )
            try:
                last_dt = datetime.fromisoformat(last_recalled)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                continue
            if last_dt < cutoff and count < min_recall_count:
                ids_to_delete.append(doc_id)

        if ids_to_delete:
            try:
                self.memories.delete(ids=ids_to_delete)
            except Exception as exc:
                logger.warning(
                    "Failed to delete stale memories during pruning",
                    extra={
                        "event": "chroma.prune_failed",
                        "details": {
                            "cutoff_days": cutoff_days,
                            "min_recall_count": min_recall_count,
                            "error": str(exc),
                        },
                    },
                )
                return 0
        return len(ids_to_delete)
