#!/usr/bin/env python3
"""将 Star-Trek-Script-Programmatics 的 TNG JSON 剧本转换为 mr.data 的 sample_lines。

用法：
    .venv/bin/python scripts/convert_tng_lines.py \
        --src /workspace/Star-Trek-Script-Programmatics/json_transcripts/tng \
        --out data/personalities/sample_lines_tng.json

转换单元为「对话段」（非单条台词），切分规则：
- 分组：场景内相邻 DATA 发言间隔（中间非 DATA 行数）<= --gap(2) → 同组
- 定界：每组向前借 <=2 行未消费台词作话题引入；consumed 消费指针保证
  段与段零文本重叠（结构性保证，非事后过滤）
- 段长上限：> --max-segment-lines(12) 时在 DATA 轮边界贪心二次切分

样本构造：
- content = 段内 DATA 台词按序 " / " 拼接（进 prompt 的风格载体）
- context = 段内全部行按序渲染 `SPEAKER: "..." / ...`，每行词边界截断
  200 字符（embedding 检索锚点，恒非空）

闸门（顺序）：段级质量闸（段内 DATA 词数合计 >= --min-words）→ 归一化
content 去重 → --max 抽样（0 = 全收）。
"""

import argparse
import json
import random
import re
from pathlib import Path

# ---- 可调常量（试跑后按召回实测调整） ----
GAP = 2                 # DATA 发言间隔 <=GAP 条他人台词 → 同段
LEAD_IN = 2             # 段首向前借的话题引入行数
MAX_SEGMENT_LINES = 12  # 段行数上限（超出在 DATA 轮边界二次切分）
MIN_WORDS = 5           # 段级质量闸：段内 DATA 词数合计下限
TRUNC = 200             # context 中每行截断字符数（词边界）


def normalize(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def trunc(s: str, n: int = TRUNC) -> str:
    s = s.strip()
    if len(s) <= n:
        return s
    return s[:n].rsplit(" ", 1)[0] + " …"


def split_groups(data_idx: list[int], gap: int) -> list[list[int]]:
    """相邻 DATA 发言间隔 <=gap 条他人台词 → 同组。"""
    groups = [[data_idx[0]]]
    for i in data_idx[1:]:
        if i - groups[-1][-1] - 1 <= gap:
            groups[-1].append(i)
        else:
            groups.append([i])
    return groups


def split_oversize(
    group: list[int], max_lines: int, lead_in: int
) -> list[tuple[list[int], int]]:
    """超长组在 DATA 轮边界贪心二次切分。

    返回 [(子组 DATA 下标列表, 子段起始下标)]；首子段引入行由调用方定界，
    后续子段起点 = 自身首 DATA 轮 - lead_in（不越过上一子段末尾）。
    """
    sub_groups = [[group[0]]]
    for i in group[1:]:
        span = i - sub_groups[-1][0] + 1  # 若并入，子段跨度（不含引入行）
        if span > max_lines:
            sub_groups.append([i])
        else:
            sub_groups[-1].append(i)
    result = []
    prev_end = -1
    for sg in sub_groups:
        start = sg[0] if prev_end < 0 else max(sg[0] - lead_in, prev_end + 1)
        result.append((sg, start))
        prev_end = sg[-1]
    return result


def build_sample(dialogue: list[dict], start: int, data_turns: list[int], character: str) -> dict:
    """段 → 样本：context = 段内全部行渲染；content = 段内 DATA 行拼接。"""
    end = data_turns[-1]
    context = " / ".join(
        f'{d["character"]}: "{trunc(d["line"])}"' for d in dialogue[start:end + 1]
    )
    content = " / ".join(dialogue[i]["line"].strip() for i in data_turns)
    return {"content": content, "context": context, "speaker": "Data"}


def collect(src: Path, character: str, gap: int, min_words: int,
            max_segment_lines: int) -> tuple[list[dict], dict]:
    """遍历全部剧集，返回 (候选样本列表, 统计)。"""
    candidates: list[dict] = []
    stats = {"episodes": 0, "data_turns": 0, "segments": 0,
             "quality_dropped": 0, "dup_dropped": 0}
    seen: set[str] = set()

    for path in sorted(src.glob("*.json")):
        ep = json.loads(path.read_text(encoding="utf-8"))
        stats["episodes"] += 1
        for scene in ep.get("scenes", []):
            dialogue = scene.get("dialogue", [])
            data_idx = [i for i, d in enumerate(dialogue)
                        if d.get("character") == character]
            if not data_idx:
                continue
            stats["data_turns"] += len(data_idx)
            consumed = 0
            for group in split_groups(data_idx, gap):
                # 段长上限：超出时在 DATA 轮边界二次切分
                if group[-1] - max(group[0] - LEAD_IN, consumed) + 1 > max_segment_lines:
                    sub_segs = split_oversize(group, max_segment_lines, LEAD_IN)
                    sub_segs[0] = (sub_segs[0][0], max(group[0] - LEAD_IN, consumed))
                else:
                    sub_segs = [(group, max(group[0] - LEAD_IN, consumed))]
                for data_turns, start in sub_segs:
                    consumed = data_turns[-1] + 1
                    stats["segments"] += 1
                    words = sum(len(normalize(dialogue[i]["line"]).split())
                                for i in data_turns)
                    if words < min_words:
                        stats["quality_dropped"] += 1
                        continue
                    cand = build_sample(dialogue, start, data_turns, character)
                    key = normalize(cand["content"])
                    if key in seen:
                        stats["dup_dropped"] += 1
                        continue
                    seen.add(key)
                    candidates.append(cand)
    return candidates, stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", required=True, type=Path, help="TNG JSON 目录")
    ap.add_argument("--out", required=True, type=Path, help="输出 sample_lines JSON")
    ap.add_argument("--character", default="DATA")
    ap.add_argument("--gap", type=int, default=GAP)
    ap.add_argument("--min-words", type=int, default=MIN_WORDS)
    ap.add_argument("--max-segment-lines", type=int, default=MAX_SEGMENT_LINES)
    ap.add_argument("--max", type=int, default=0, help="抽样上限；0 = 全收")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    candidates, stats = collect(args.src, args.character, args.gap,
                                args.min_words, args.max_segment_lines)
    if args.max > 0 and len(candidates) > args.max:
        random.Random(args.seed).shuffle(candidates)
        candidates = candidates[:args.max]

    args.out.write_text(
        json.dumps(candidates, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    kept = stats["segments"] - stats["quality_dropped"] - stats["dup_dropped"]
    stats["written"] = len(candidates)
    stats["segment_kept_ratio"] = f"{kept}/{stats['segments']}"
    print(f"stats: {stats}")
    print(f"written: {len(candidates)} segments -> {args.out}")


if __name__ == "__main__":
    main()
