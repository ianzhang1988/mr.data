#!/usr/bin/env python
"""搜索后端对比测试：旧包 duckduckgo_search vs 新包 ddgs。

在能连外网的环境跑（容器内搜索引擎不可达，测不了）：

    .venv/bin/python scripts/test_ddgs.py

哪个包可导入就测哪个，都没有则提示安装。
"""

import sys

QUERIES = [
    "北京 近期 演出 展览 推荐 2025",
    "北京 演出 展览",
    "Beijing exhibitions events November 2026",
]


def run(name: str, ddgs_cls) -> None:
    print(f"\n########## {name} ##########")
    for q in QUERIES:
        print(f"=== query: {q}")
        try:
            with ddgs_cls() as d:
                rs = d.text(q, max_results=5)
            if not rs:
                print("  -> None/empty")
            for r in rs or []:
                print("  -", (r.get("title") or "")[:60], "|", (r.get("href") or "")[:80])
        except Exception as e:
            print("  -> EXC:", type(e).__name__, str(e)[:150])


def main() -> None:
    tested = False
    try:
        from ddgs import DDGS as NewDDGS
        run("ddgs (new)", NewDDGS)
        tested = True
    except ImportError:
        print("ddgs 未安装（pip install ddgs）")
    try:
        import warnings
        warnings.filterwarnings("ignore")
        from duckduckgo_search import DDGS as OldDDGS
        run("duckduckgo_search (old)", OldDDGS)
        tested = True
    except ImportError:
        print("duckduckgo_search 未安装")
    if not tested:
        sys.exit(1)


if __name__ == "__main__":
    main()
