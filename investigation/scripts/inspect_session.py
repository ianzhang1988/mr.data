#!/usr/bin/env python
"""会话调查脚本：查看最近会话列表 / 导出某会话的完整对话（含 metadata）。

用法（在仓库根目录）：

    # 列出最近 10 个会话
    .venv-ct/bin/python scripts/inspect_session.py list

    # 导出指定会话（id 支持前缀），含 inner_monologue / blocks / references
    .venv-ct/bin/python scripts/inspect_session.py show b5f407aa

    # 只看 user/assistant 内容，不打印 metadata
    .venv-ct/bin/python scripts/inspect_session.py show b5f407aa --no-meta

    # metadata 里长字段截断到 N 字符（默认 500，0 表示不截断）
    .venv-ct/bin/python scripts/inspect_session.py show b5f407aa --truncate 200
"""

from __future__ import annotations

import argparse
import json
import sys

from mr_data.db.postgres import PostgresStore, _POOLS, _POOLS_LOCK


def _close_pools() -> None:
    """退出前显式关池，避免 pgembed 线程池停止警告。"""
    with _POOLS_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        try:
            pool.close()
        except Exception:
            pass


def list_sessions(pg: PostgresStore, limit: int) -> None:
    with pg._cursor() as cur:
        cur.execute(
            "SELECT id, status, created_at, closed_at, "
            "(SELECT count(*) FROM dialogue_logs d WHERE d.session_id = s.id) AS turns "
            "FROM sessions s ORDER BY created_at DESC LIMIT %s",
            (limit,),
        )
        rows = cur.fetchall()
    for r in rows:
        closed = f"{r['closed_at']:%H:%M:%S}" if r["closed_at"] else "-"
        print(
            f"{r['id']}  {r['status']:<8}  turns={r['turns']:<4} "
            f"{r['created_at']:%Y-%m-%d %H:%M:%S} → {closed}"
        )


def _find_session(pg: PostgresStore, prefix: str) -> str:
    with pg._cursor() as cur:
        cur.execute("SELECT id FROM sessions WHERE id::text LIKE %s", (prefix + "%",))
        rows = cur.fetchall()
    if not rows:
        sys.exit(f"找不到 session id 前缀 {prefix!r}")
    if len(rows) > 1:
        sys.exit(f"前缀 {prefix!r} 匹配到多个会话: {[str(r['id']) for r in rows]}")
    return str(rows[0]["id"])


def _truncate_value(value, limit: int):
    if isinstance(value, str) and limit and len(value) > limit:
        return value[:limit] + f"...<{len(value) - limit} chars>"
    if isinstance(value, list):
        return [_truncate_value(v, limit) for v in value]
    if isinstance(value, dict):
        return {k: _truncate_value(v, limit) for k, v in value.items()}
    return value


def show_session(pg: PostgresStore, prefix: str, show_meta: bool, truncate: int) -> None:
    session_id = _find_session(pg, prefix)
    with pg._cursor() as cur:
        cur.execute(
            "SELECT id, role, content, metadata, created_at, attribution_status "
            "FROM dialogue_logs WHERE session_id = %s ORDER BY id",
            (session_id,),
        )
        rows = cur.fetchall()
    print(f"=== session {session_id}  共 {len(rows)} 条 ===\n")
    for r in rows:
        print(f"--- #{r['id']} [{r['role']}] {r['created_at']:%H:%M:%S} "
              f"attr={r['attribution_status']} ---")
        print(r["content"])
        if show_meta and r["metadata"]:
            meta = _truncate_value(r["metadata"], truncate)
            print("metadata:", json.dumps(meta, ensure_ascii=False, indent=2))
        print()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list", help="列出最近会话")
    p_list.add_argument("--limit", type=int, default=10)
    p_show = sub.add_parser("show", help="导出会话对话")
    p_show.add_argument("session", help="session id（支持前缀）")
    p_show.add_argument("--no-meta", action="store_true", help="不打印 metadata")
    p_show.add_argument("--truncate", type=int, default=500,
                        help="metadata 长字段截断字符数，0 不截断")
    args = parser.parse_args()

    pg = PostgresStore()
    try:
        if args.cmd == "list":
            list_sessions(pg, args.limit)
        else:
            show_session(pg, args.session, not args.no_meta, args.truncate)
    finally:
        _close_pools()


if __name__ == "__main__":
    main()
