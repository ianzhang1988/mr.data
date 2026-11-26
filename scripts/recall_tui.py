#!/usr/bin/env python3
"""人格素材召回测试 TUI：加载转换出的 sample_lines JSON，embed 到 JSON 同目录
的 Chroma 库（recall_chroma/），交互式输入查询返回 top_k 格式化结果。

用法：
    .venv/bin/python scripts/recall_tui.py \
        --data data/personalities/sample_lines_tng.json [--top-k 5]

说明：
- 入库逻辑复用 cli.py ingest 的语义（line_doc_id 幂等，重跑自动跳过）
- 查询直接走 collection.query 拿 distance 分数（线上 query_personality 会丢弃
  距离，测试排序质量需要它）；为此访问 ChromaStore 私有成员
  _personality_embedding_fn——仅限本测试脚本，不进 src
- 命令：q/quit/exit 退出；空行忽略；其余输入一律作为查询
"""

import argparse
import textwrap
from pathlib import Path

from mr_data.db.chroma import ChromaStore, line_doc_id
from mr_data.models import PersonalitySampleLine
from mr_data.models.personality import PersonalityDocMetadata


BATCH = 64  # 批量 embedding 批大小（调大可减少 chroma 索引全量重写次数）
            # 注：不要用多进程并行——核数充足时单进程 intra-op 并行更快
            # （实测 8 核 648ms/条 vs parallel=4 的 3798ms/条，进程互相踩踏）


def load_and_ingest(store: ChromaStore, data_path: Path) -> None:
    """加载 sample_lines JSON 并幂等入库。

    写入形状与 ChromaStore.add_personality_event 完全一致（documents=embedding_text、
    metadata 走 PersonalityDocMetadata.to_chroma_metadata、source_id=doc_id），
    仅改为批量 embedding 以加速批量导入；幂等语义同 cli.py ingest。
    """
    import json
    raw = json.loads(data_path.read_text(encoding="utf-8"))
    lines = [PersonalitySampleLine.model_validate(item) for item in raw]
    existing_ids = set(store.personality.get(include=[])["ids"])  # 只要 ids
    todo = []
    skipped = 0
    for line in lines:
        doc_id = line_doc_id(line.speaker, line.content, line.context)
        if doc_id in existing_ids:
            skipped += 1
            continue
        existing_ids.add(doc_id)
        todo.append((doc_id, line))

    added = 0
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        # 与 add_personality_event 一致：context 优先，空则回退 content
        texts = [line.context if line.context else line.content
                 for _, line in chunk]
        embs = store._personality_embedding_fn(texts)
        store.personality.add(
            ids=[doc_id for doc_id, _ in chunk],
            documents=texts,
            embeddings=list(embs),
            metadatas=[PersonalityDocMetadata(
                utterance=line.content,
                context=line.context or "",
                speaker=line.speaker,
                source_type="line",
                source_id=doc_id,
            ).to_chroma_metadata() for doc_id, line in chunk],
        )
        added += len(chunk)
        print(f"  ingested {added}/{len(todo)}", flush=True)
    print(f"loaded {len(lines)} lines (added {added}, skipped {skipped})\n")


def query_once(store: ChromaStore, q: str, top_k: int) -> None:
    # 直接 collection.query 拿 distance；query_personality 不返回分数
    emb = store._personality_embedding_fn([q])[0]
    res = store.personality.query(query_embeddings=[emb], n_results=top_k)
    if not res["ids"][0]:
        print("  (no results)\n")
        return
    for rank, doc_id in enumerate(res["ids"][0], 1):
        dist = res["distances"][0][rank - 1]
        try:
            meta = PersonalityDocMetadata.from_chroma_metadata(
                res["metadatas"][0][rank - 1])
        except Exception:
            # 对齐线上 query_personality 的脏文档容忍：跳过不崩
            print(f"  #{rank}  dist={dist:.4f}  [dirty doc skipped] {doc_id[:20]}…")
            continue
        print(f"  #{rank}  dist={dist:.4f}  [{meta.source_type}] {doc_id[:20]}…")
        for ln in textwrap.wrap(f"content: {meta.utterance}", width=100,
                                subsequent_indent="           "):
            print(f"    {ln}")
        ctx = meta.context
        if len(ctx) > 300:
            ctx = ctx[:300] + "…"
        for ln in textwrap.wrap(f"context: {ctx}", width=100,
                                subsequent_indent="           "):
            print(f"    {ln}")
        print()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", type=Path,
                    default=Path("data/personalities/sample_lines_tng.json"),
                    help="转换出的 sample_lines JSON（默认 data/personalities/"
                         "sample_lines_tng.json；库目录取其同级 recall_chroma/）")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--rebuild", action="store_true",
                    help="删除既有 recall_chroma 重建（JSON 重新生成后必用，"
                         "否则新旧文档混杂污染召回结果）")
    args = ap.parse_args()

    persist_dir = args.data.resolve().parent / "recall_chroma"
    if args.rebuild and persist_dir.exists():
        import shutil
        shutil.rmtree(persist_dir)
        print(f"rebuilt: {persist_dir} removed")
    print(f"chroma: {persist_dir}")
    store = ChromaStore(persist_dir=str(persist_dir))
    load_and_ingest(store, args.data)

    while True:
        try:
            q = input("recall> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not q:
            continue
        if q.lower() in ("q", "quit", "exit"):
            break
        query_once(store, q, args.top_k)


if __name__ == "__main__":
    main()
