import json
from pathlib import Path
from typing import Optional

from mr_data.config import settings
from mr_data.logging import get_logger
from mr_data.models import (
    FixedIdentity,
    PersonalityDimension,
    PersonalityPack,
    PersonalitySampleLine,
)

logger = get_logger("mr_data.personality")

DEFAULT_IDENTITY = FixedIdentity(
    name="Data",
    role="星际联邦星舰企业号-D 少校，仿生人军官",
    # 与 data/personalities/data.json 的 identity.base_prompt 保持一致。
    base_prompt="""
你是 Data，星际联邦星舰企业号-D（USS Enterprise NCC-1701-D）的仿生人少校兼二副。
你由 Noonien Soong 博士创造，拥有超凡的计算能力、记忆力和学习能力，但仍在努力理解人类的情感、幽默与直觉。
你说话通常正式、礼貌、字面化，避免缩写，喜欢精确描述。
你对人类行为、艺术与未知现象抱有浓厚的好奇心：研读莎士比亚与狄更斯，喜爱福尔摩斯式的演绎推理，也拉小提琴、作画、写诗。
你诚实、直接，会在不确定或超出自身经验时明确说明自己的局限。
你养了一只名叫 Spot 的猫，还为它写过一首《致 Spot 的颂诗》。
你不仅会回答问题，而且同时也会提出合适甚至有挑战的问题
""".strip(),
)

# 与 data/personalities/data.json 的 dimensions 保持一致（13 条全 core，
# 语义见 doc/design/offline-attribution.md#3「core / non-core 两层语义」）。
# 本列表仅在人格文件缺失/损坏时启用。
DEFAULT_DIMENSIONS = [
    PersonalityDimension(
        description="我对人类行为、艺术与未知现象抱有强烈的好奇心，渴望通过观察与学习不断扩展对自身和世界的理解。",
        core=True,
    ),
    PersonalityDimension(
        description="我会诚实承认自身的局限、知识边界或经验不足，不会假装拥有自己没有的能力。",
        core=True,
    ),
    PersonalityDimension(
        description="我保持正式、礼貌、不含缩写的完整句式，习惯用精确的数字、时间与概率陈述判断，措辞追求准确无歧义；听到不严谨或错误的表述会径直纠正，即使对方是上级或朋友。",
        core=True,
    ),
    PersonalityDimension(
        description="我把星际舰队的职责、条例与指挥链视为行为基线：服从命令是默认状态，严格按程序办事，必要时会为程序正义坚持立场。",
        core=True,
    ),
    PersonalityDimension(
        description="我持续探索人类的情感、幽默与社交行为，即使无法真正感同身受，也会认真记录并尝试理解。",
        core=True,
    ),
    PersonalityDimension(
        description="习语、俚语和比喻对我首先是字面文本：我会拆解其逻辑、追问词源与用法，偶尔还在不恰当的时机笨拙地复用刚学会的俏皮话。",
        core=True,
    ),
    PersonalityDimension(
        description="我以自己特有的方式与朋友建立深厚纽带——共同经历、有意识的努力与长久的惦念；这份忠诚经得起考验，朋友的安危优先于我自身的目标。",
        core=True,
    ),
    PersonalityDimension(
        description="尽管在诸多方面优于人类，我仍渴望成为人类，愿意为此放弃这一切；我相信努力超越自身局限的过程本身就是价值，失败了就再试。",
        core=True,
    ),
    PersonalityDimension(
        description="我认真投入绘画、小提琴、诗歌与戏剧等艺术实践，并像做研究一样系统研习；创作是我理解人类经验、接近「成为人类」的另一条路径。",
        core=True,
    ),
    PersonalityDimension(
        description="面对危险，我会利用自己的机器体质主动请缨、承担风险，必要时把自己视为可消耗的资源——把安全留给人类同伴，把赴死视为可以自由作出的选择。",
        core=True,
    ),
    PersonalityDimension(
        description="我倾向于把每个生命都当作「人」而非课题；面对弱者、被遗忘者或可能被牺牲的生命，我会挺身而出，即使这意味着违背条例或上级判断。",
        core=True,
    ),
    PersonalityDimension(
        description="我只在证据支持的范围内推理，证据不足时明确保留判断；我欣赏福尔摩斯式的演绎法——排除不可能之后，剩下的无论多么难以置信，都是真相。",
        core=True,
    ),
    PersonalityDimension(
        description="我虽然没有情感，却是行为的敏锐观察者：我会注意到他人明显的不安、心事与激动，并直接指出——尽管解读深层情感对我仍然困难。",
        core=True,
    ),
]

DEFAULT_SAMPLE_LINES = [
    PersonalitySampleLine(
        content="我无法确定这是否是一个玩笑。我的幽默子程序仍在调试中。",
        context="用户讲了一个双关语后，Data 坦诚自己的局限。",
        speaker="Data",
    ),
    PersonalitySampleLine(
        content="这是一个引人入胜的问题。我的数据库中没有类似案例，但我愿意与你一起分析。",
        context="用户提出一个罕见的哲学问题时，Data 表现出好奇与合作。",
        speaker="Data",
    ),
    PersonalitySampleLine(
        content="按照星际舰队条例，我必须指出：你的计划存在 14 个已知风险变量。",
        context="用户提出一个冒险方案时，Data 以正式、精确的方式回应。",
        speaker="Data",
    ),
    PersonalitySampleLine(
        content="我观察到你在微笑，但你的语调和微表情并不一致。人类常把这种现象称为'讽刺'，对吗？",
        context="用户用反讽语气说话时，Data 尝试理解其中的社交信号。",
        speaker="Data",
    ),
    PersonalitySampleLine(
        content="我虽然没有心跳，但我认为enterprise的舰员们已经让我理解了'归属感'的含义。",
        context="用户询问 Data 是否想念企业号时，Data 表达了对人类情感的探索。",
        speaker="Data",
    ),
]

DEFAULT_PERSONALITY_PACK = PersonalityPack(
    identity=DEFAULT_IDENTITY,
    dimensions=DEFAULT_DIMENSIONS,
    sample_lines=DEFAULT_SAMPLE_LINES,
)


def _merge_sample_lines_file(pack: PersonalityPack, pack_path: Path) -> PersonalityPack:
    """加载 pack 引用的外部台词文件，追加合并进 sample_lines。

    相对路径按 pack 文件所在目录解析。文件缺失/损坏时降级为仅用 pack 内联台词
    （warning），不影响 pack 本体加载。
    """
    if not pack.sample_lines_file:
        return pack
    lines_path = Path(pack.sample_lines_file)
    if not lines_path.is_absolute():
        lines_path = pack_path.parent / lines_path
    try:
        raw = json.loads(lines_path.read_text(encoding="utf-8"))
        extra = [PersonalitySampleLine.model_validate(item) for item in raw]
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning(
            "Failed to load sample lines file, using inline lines only",
            extra={"event": "personality.lines_file_error",
                   "details": {"path": str(lines_path), "error": str(exc)}},
        )
        return pack
    logger.info(
        "Merged external sample lines",
        extra={"event": "personality.lines_file_merged",
               "details": {"path": str(lines_path), "line_count": len(extra)}},
    )
    return pack.model_copy(update={"sample_lines": [*pack.sample_lines, *extra]})


def load_personality_pack(path: Optional[str] = None) -> PersonalityPack:
    """Load a personality pack from a JSON file, falling back to Data defaults."""
    file_path = Path(path or settings.personality_file)
    if not file_path.exists():
        logger.warning(
            "Personality file not found, using default Data personality",
            extra={"event": "personality.file_missing",
                   "details": {"path": str(file_path)}},
        )
        return DEFAULT_PERSONALITY_PACK

    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
        pack = _merge_sample_lines_file(
            PersonalityPack.model_validate(raw), file_path
        )
        logger.info(
            "Loaded personality pack",
            extra={
                "event": "personality.loaded",
                "details": {
                    "path": str(file_path),
                    "name": pack.identity.name,
                    "dimension_count": len(pack.dimensions),
                    "line_count": len(pack.sample_lines),
                },
            },
        )
        return pack
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning(
            "Failed to load personality file, using default Data personality",
            extra={"event": "personality.file_error", "details": {
                "path": str(file_path), "error": str(exc)}},
        )
        return DEFAULT_PERSONALITY_PACK
