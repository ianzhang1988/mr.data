"""PromptAssembler 预算分配的 priority 梯度测试（改进 48）。"""

from conftest import capture_events, open_log_propagation

from mr_data.llm.tokenizer import TokenCounter
from mr_data.online.prompt_assembly import PromptAssembler, PromptSection


class FakeLLM:
    """chat 返回确定性短文本，避免真实 LLM 调用。"""

    def chat(self, system, user, temperature=0.0):
        return "压缩后"


def _assembler():
    return PromptAssembler(FakeLLM())


def _text(name: str, fitted: list[tuple[PromptSection, str]]) -> str:
    return dict((s.name, t) for s, t in fitted)[name]


def test_fit_under_budget_returns_verbatim():
    sections = [
        PromptSection("system", "系统提示", 100, "system"),
        PromptSection("web", "网页内容" * 50, 40, "assistant"),
    ]
    fitted = _assembler().fit_sections(sections, limit=100000)
    assert _text("system", fitted) == "系统提示"
    assert _text("web", fitted) == "网页内容" * 50


def test_priority_gradient_keeps_high_priority_verbatim(caplog, monkeypatch):
    """预算只够装一个时，priority 70 的 personality 原文保留，web 被压缩；
    按比例压缩记录 prompt.section_compressed（截断调查改进项 A5）。"""
    _open_log(caplog, monkeypatch)
    personality_text = "人格素材" * 20
    web_text = "网页资料" * 500
    sections = [
        PromptSection("personality", personality_text, 70, "assistant"),
        PromptSection("web", web_text, 40, "assistant"),
    ]
    asm = _assembler()
    from mr_data.llm.tokenizer import TokenCounter

    counter = TokenCounter()
    personality_tokens = counter.count(personality_text)
    web_tokens = counter.count(web_text)
    assert web_tokens > personality_tokens * 5
    # 预算：装得下 personality 全文，但装不下 web。
    limit = personality_tokens + personality_tokens // 2

    fitted = asm.fit_sections(sections, limit)
    assert _text("personality", fitted) == personality_text
    web_fitted = _text("web", fitted)
    assert web_fitted != web_text
    assert len(web_fitted) < len(web_text) // 10

    compressed = _records(caplog, "prompt.section_compressed")
    assert [r.details["section"] for r in compressed] == ["web"]
    assert compressed[0].details["target_tokens"] > 0
    assert compressed[0].details["original_tokens"] > compressed[0].details["target_tokens"]


def test_same_priority_shares_budget_proportionally(monkeypatch):
    """同优先级组装不下时，按体积分摊剩余预算。"""
    big = "甲" * 1200
    small = "乙" * 300
    sections = [
        PromptSection("big", big, 50, "assistant"),
        PromptSection("small", small, 50, "assistant"),
    ]
    asm = _assembler()
    from mr_data.llm.tokenizer import TokenCounter

    counter = TokenCounter()
    total = counter.count(big) + counter.count(small)
    limit = total // 2

    targets: dict[str, int] = {}

    def fake_compress(text, target):
        targets["big" if text == big else "small"] = target
        return "压缩后"

    monkeypatch.setattr(asm, "_compress_text", fake_compress)
    fitted = asm.fit_sections(sections, limit)

    assert set(targets) == {"big", "small"}
    # 体积大的分到的预算更多，且两者之和不超过预算。
    assert targets["big"] > targets["small"]
    assert targets["big"] + targets["small"] <= limit
    assert _text("big", fitted) == "压缩后"
    assert _text("small", fitted) == "压缩后"


def test_must_keep_extreme_overage_uses_priority_gradient(monkeypatch):
    """极端超预算时 must_keep 内部也按 priority 降序注水：100 原文保留。"""
    system_text = "系统" * 10
    identity_text = "身份" * 400
    user_input_text = "输入" * 400
    sections = [
        PromptSection("system", system_text, 100, "system"),
        PromptSection("identity", identity_text, 90, "system"),
        PromptSection("user_input", user_input_text, 80, "user"),
    ]
    asm = _assembler()
    from mr_data.llm.tokenizer import TokenCounter

    counter = TokenCounter()
    system_tokens = counter.count(system_text)
    total = sum(counter.count(s.text) for s in sections)
    # must_keep 总体超限，但 system 单独装得下。
    limit = system_tokens + system_tokens // 2
    assert limit < total

    monkeypatch.setattr(asm, "_compress_text", lambda text, target: "压缩后")
    fitted = asm.fit_sections(sections, limit)

    assert _text("system", fitted) == system_text
    # 预算被 system 用完后，identity / user_input 只能压缩或省略。
    assert _text("identity", fitted) != identity_text
    assert _text("user_input", fitted) != user_input_text


def test_exhausted_budget_yields_omission_placeholder(caplog, monkeypatch):
    """预算耗尽后，低优先级段输出省略占位符；
    省略占位记录 prompt.section_omitted（截断调查改进项 A5）。"""
    _open_log(caplog, monkeypatch)
    personality_text = "人格" * 100
    memory_text = "记忆" * 100
    web_text = "网页" * 100
    sections = [
        PromptSection("personality", personality_text, 70, "assistant"),
        PromptSection("memory", memory_text, 60, "assistant"),
        PromptSection("web", web_text, 40, "assistant"),
    ]
    asm = _assembler()
    from mr_data.llm.tokenizer import TokenCounter

    counter = TokenCounter()
    personality_tokens = counter.count(personality_text)
    # 预算仅够 personality 全文 + 一点点零头。
    limit = personality_tokens + 2

    fitted = asm.fit_sections(sections, limit)
    assert _text("personality", fitted) == personality_text
    # 行为面：web 段被省略占位替换——占位短且不含被省略内容（文案不锁）。
    web_fitted = _text("web", fitted)
    assert 0 < len(web_fitted) < len(web_text)
    assert "网页" not in web_fitted
    omitted = _records(caplog, "prompt.section_omitted")
    assert [r.details["section"] for r in omitted] == ["web"]
    assert omitted[0].details["target_tokens"] == 0
    assert omitted[0].details["original_tokens"] == counter.count(web_text)


def _records(caplog, event: str):
    return capture_events(caplog, event)


def _open_log(caplog, monkeypatch, logger_name="mr_data.online"):
    open_log_propagation(caplog, monkeypatch, logger_name)


def test_must_keep_overage_omits_adjustable_with_log(caplog, monkeypatch):
    """must_keep 已超限时 adjustable 整体省略并记录（截断调查改进项 A5）。"""
    _open_log(caplog, monkeypatch)
    high_text = "核心" * 500
    low_text = "低优" * 50
    sections = [
        PromptSection("high", high_text, 90, "assistant"),
        PromptSection("low", low_text, 40, "assistant"),
    ]
    asm = _assembler()
    counter = TokenCounter()
    limit = counter.count(high_text) // 2

    fitted = asm.fit_sections(sections, limit)

    # 行为面：low 段被省略占位替换——占位短且不含被省略内容（文案不锁）。
    low_fitted = _text("low", fitted)
    assert 0 < len(low_fitted) < len(low_text)
    assert "低优" not in low_fitted
    omitted = _records(caplog, "prompt.section_omitted")
    assert [r.details["section"] for r in omitted] == ["low"]
    assert omitted[0].details["target_tokens"] == 0
    assert omitted[0].details["original_tokens"] == counter.count(low_text)


class OvershootingFakeLLM:
    """chat 返回远超目标的超长文本（LLM 压缩结果超发场景，D.19）。"""

    def chat(self, system, user, temperature=0.0):
        return "超长压缩结果" * 5000


class FailingFakeLLM:
    """chat 抛异常（LLM 压缩失败场景，D.19）。"""

    def chat(self, system, user, temperature=0.0):
        raise RuntimeError("llm unavailable")


def test_compress_result_overshoot_hard_truncated_to_target():
    """LLM 压缩结果超发时，输出被 token 回验硬截到 target 以内（D.19）。"""
    asm = PromptAssembler(OvershootingFakeLLM())
    target = 50
    text = "原始内容" * 500
    result = asm._compress_text(text, target)
    assert TokenCounter().count(result) <= target


def test_compress_llm_failure_hard_truncates_head_not_original():
    """LLM 压缩失败时，返回按 target 硬截的头部（token ≤ target、prefix 自原文），
    而非原文全长（D.19）。"""
    asm = PromptAssembler(FailingFakeLLM())
    target = 50
    text = "原文头部内容" * 500
    result = asm._compress_text(text, target)
    assert result != text
    assert len(result) < len(text)
    assert TokenCounter().count(result) <= target
    assert text.startswith(result)
