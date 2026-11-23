from dataclasses import dataclass

from mr_data.llm.tokenizer import TokenCounter
from mr_data.logging import get_logger

logger = get_logger("mr_data.online")


def _log_section_action(event: str, section: "PromptSection", target_tokens: int, original_tokens: int) -> None:
    """记录 section 被省略/压缩的可见性日志（截断调查改进项 A5）。"""
    logger.info(
        f"Prompt section {event.split('_', 1)[1]}: {section.name}",
        extra={
            "event": event,
            "details": {
                "section": section.name,
                "target_tokens": target_tokens,
                "original_tokens": original_tokens,
            },
        },
    )


@dataclass
class PromptSection:
    """Prompt 组装中的一个分块。"""

    name: str
    text: str
    priority: int
    role: str  # "system" | "assistant" | "user"


def wrap_section(tag: str, text: str) -> str:
    """Wrap a section of context materials in XML-style tags for clarity."""
    body = text if text else "（无）"
    return f"<{tag}>\n{body}\n</{tag}>"


def build_messages(fitted: list[tuple[PromptSection, str]]) -> list[dict]:
    """Group fitted sections into OpenAI-style messages by role."""
    role_texts: dict[str, list[str]] = {}
    for section, text in fitted:
        if not text:
            continue
        role_texts.setdefault(section.role, []).append(text)
    messages = []
    for role in ("system", "assistant", "user"):
        if role in role_texts:
            messages.append(
                {"role": role, "content": "\n\n".join(role_texts[role])})
    return messages


def _truncate_head_to_token_budget(text: str, budget_tokens: int) -> str:
    """纯头部截 text 至 budget_tokens 内：中文 ~2 字/token 估切口，真实计数

    超发则砍半递减兜底。预算内原文直出（D.19：压缩失败的硬保证路径）。
    """
    if budget_tokens <= 0:
        return ""
    counter = TokenCounter()
    if counter.count(text) <= budget_tokens:
        return text
    cut = text[: budget_tokens * 2]
    while cut and counter.count(cut) > budget_tokens:
        cut = cut[: len(cut) // 2]
    return cut


class PromptAssembler:
    def __init__(self, llm):
        self.llm = llm

    def fit_sections(
        self, sections: list[PromptSection], limit: int
    ) -> list[tuple[PromptSection, str]]:
        """Assemble prompt sections, compressing lower-priority ones if over token budget."""
        counter = TokenCounter()
        section_tokens = [(s, counter.count(s.text)) for s in sections]
        total = sum(t for _, t in section_tokens)
        if total <= limit:
            return [(s, s.text) for s, _ in section_tokens]

        must_keep = [(s, t) for s, t in section_tokens if s.priority >= 80]
        adjustable = [(s, t) for s, t in section_tokens if s.priority < 80]
        must_total = sum(t for _, t in must_keep)

        fitted_map: dict[str, str] = {}
        if must_total >= limit:
            # Even high-priority sections exceed the budget; compress them proportionally.
            fitted_map = self._compress_to_budget(must_keep, limit)
            for s, t in adjustable:
                fitted_map[s.name] = f"（{s.name} 因上下文限制已省略）"
                _log_section_action("prompt.section_omitted", s, 0, t)
        else:
            remaining = limit - must_total
            fitted_map = self._compress_to_budget(adjustable, remaining)
            for s, _ in must_keep:
                fitted_map[s.name] = s.text

        return [(s, fitted_map.get(s.name, s.text)) for s, _ in section_tokens]

    def _compress_to_budget(
        self, section_tokens: list[tuple[PromptSection, int]], budget: int
    ) -> dict[str, str]:
        """Compress sections to fit budget by greedy water-filling, highest priority first.

        Sections are grouped by priority (descending). A group that fits entirely
        in the remaining budget is kept verbatim; the first group that does not
        fit shares the remainder proportionally by size; lower-priority groups
        are replaced with an omission placeholder.
        """
        total = sum(t for _, t in section_tokens)
        fitted: dict[str, str] = {}
        if total <= budget:
            for s, _ in section_tokens:
                fitted[s.name] = s.text
            return fitted

        groups: dict[int, list[tuple[PromptSection, int]]] = {}
        for s, t in section_tokens:
            groups.setdefault(s.priority, []).append((s, t))

        remaining = budget
        for priority in sorted(groups, reverse=True):
            group = groups[priority]
            group_total = sum(t for _, t in group)
            if remaining <= 0:
                for s, t in group:
                    fitted[s.name] = f"（{s.name} 因上下文限制已省略）"
                    _log_section_action("prompt.section_omitted", s, 0, t)
                continue
            if group_total <= remaining:
                for s, _ in group:
                    fitted[s.name] = s.text
                remaining -= group_total
                continue
            # The first group that does not fit shares the remainder by size.
            for s, t in group:
                target = max(int(remaining * (t / group_total)), 1)
                if t <= target:
                    fitted[s.name] = s.text
                else:
                    fitted[s.name] = self._compress_text(s.text, target)
                    _log_section_action("prompt.section_compressed", s, target, t)
            remaining = 0
        return fitted

    def _compress_text(self, text: str, target_tokens: int) -> str:
        """Use LLM to compress text to target_tokens; hard-guarantee fallback (D.19).

        硬保证：无论 LLM 成功或失败，返回结果的 token 数 ≤ target_tokens，
        因而 fit_sections 各分段之和 ≤ 预算 ⇒ 总量必然 ≤ 预算。
        """
        counter = TokenCounter()
        if counter.count(text) <= target_tokens:
            return text
        system = f"请将以下内容压缩到大约 {target_tokens} token 以内，保留关键事实和语义，不要输出解释："
        try:
            # Pre-truncate input so the compression prompt itself stays reasonable.
            max_input_chars = max(target_tokens * 8, 500)
            input_text = text[:max_input_chars]
            compressed = self.llm.chat(system, input_text, temperature=0.3)
        except Exception as exc:
            logger.warning(
                "LLM compression failed, falling back to hard truncation",
                extra={
                    "event": "prompt.compress_failed",
                    "details": {
                        "target_tokens": target_tokens,
                        "text_chars": len(text),
                        "error": str(exc),
                    },
                },
            )
            compressed = _truncate_head_to_token_budget(text, target_tokens)
        # Hard guarantee: the compressed result must fit the token budget.
        if counter.count(compressed) > target_tokens:
            compressed = _truncate_head_to_token_budget(compressed, target_tokens)
        return compressed
