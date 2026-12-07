"""用户意图分析 —— 强口令与 JEV / 大模型。

只有两关；任一关没有识别出可靠意图就转 qa 意图澄清：

1. **强关键字（口令级）直通**：命中即定，不调任何模型。这类词是明确指令（「出方案」
   「实施」），没有歧义。
2. **JEV / 大模型**：按所选模式二选一。未配置、超时、报错、非法标签或低置信度都
   返回 ``qa + needs_clarification``，不再用弱关键字或默认值猜意图。

分类阶段区分 qa / plan / review / coding。纯审查由 Coding 主控派 reviewer；
执行仓库变更与交付仍由完整 Coding 流程负责。

**弱关键字**只作为判定器提示词里的线索，不单独定案。

另有 ``force_llm=True`` 的变体：跳过第 1 关直接问判定器，供「智能体自述做不了、
要纠正口令误判」那条路使用（见 ``detect_intent`` 与 ``tools/handoff.py``）。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage

logger = logging.getLogger(__name__)

# review 只交付审查结论；修复和交付属于 coding。
TASK_TYPES: tuple[str, ...] = (
    "skill-manager",  # 平台技能的讨论、分析、依赖准备与管理
    "coding",  # 执行仓库变更与交付
    "plan",  # 计划 / 方案 / 设计
    "review",  # 审查代码改动
    "qa",  # 提问（默认兜底）
)

@dataclass(frozen=True)
class IntentRule:
    """一条意图规则：命中任一关键词且未命中任何 excludes 才算成立。

    ``strong`` 是口令级词（命中即定），``weak`` 是线索级词（只提示、只兜底）。
    """

    intent: str
    strong: tuple[str, ...] = ()
    weak: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()


# 规则顺序敏感：越具体越靠前，先成立的胜出。
_RULES: tuple[IntentRule, ...] = (
    IntentRule(
        "skill-manager",
        strong=(
            "创建平台 skill", "更新平台 skill", "删除平台 skill", "创建平台技能",
            "更新平台技能", "删除平台技能", "创建一个 skill", "创建一个技能",
            "做成 skill", "做成技能", "创建skill", "生成skill",
        ),
        weak=("skill", "技能", "草稿"),
        excludes=("如何", "怎么", "是什么", "功能", "接口", "实现", "可以吗", "能不能"),
    ),
    IntentRule(
        "plan",
        strong=(
            "实现方案", "技术方案", "设计方案", "做方案", "出方案", "出个方案",
            "给个方案", "计划", "规划",
        ),
        weak=("plan",),
        # 「设计模式」是知识话题，不是要方案
        excludes=("设计模式",),
    ),
    IntentRule(
        "coding",
        strong=(
            "实施", "动手改", "开始改", "按这个方案做", "按方案做", "写代码", "修改代码",
            "改代码", "提 pr", "提个 pr", "提个pr", "开 pr", "开pr", "提交 pr", "创建 pr",
            "按评审意见", "根据评审意见", "按审查意见", "根据审查意见",
            "修复评审意见", "修复审查意见", "修复P1", "修复P2", "修复P3",
            "修复p1", "修复p2", "修复p3", "修复全部", "修改所有PR问题",
            "审查并修复", "评审并修复", "审查后直接修复", "评审后直接修复", "返工",
            "写文档", "补文档", "更新文档", "修改文档", "改文档", "写技术文档",
            "补技术文档", "修改技术文档", "更新 readme", "更新readme", "写 readme",
            "写readme", "修改 readme", "修改readme", "更新 agent.md", "更新agent.md",
            "写 agent.md", "写agent.md", "更新 agents.md", "更新agents.md",
            "写 agents.md", "写agents.md",
        ),
        weak=(
            "实现", "开发", "重构", "修复", "新增",
            "功能", "bug", "feature", "改一下", "加上", "去掉", "加一个",
            "评审提", "审查提", "代码审查", "代码评审", "审查", "评审",
        ),
        # 这些是「问怎么实现」，属于问答而非让你动手写
        excludes=(
            "怎么实现", "如何实现", "实现原理", "功能介绍", "功能是什么", "功能有哪些",
            "文档方案", "写文档的方案", "文档提纲", "文档结构", "怎么写文档", "如何写文档",
            "不要写",
        ),
    ),
    IntentRule(
        "review",
        strong=(
            "审查 pr", "审查pr", "评审 pr", "评审pr", "review pr",
            "审查 #", "评审 #", "review #",
            "审查当前 diff", "审查一下当前 diff", "评审当前 diff",
            "只做代码审查", "只审查代码", "帮我审查代码", "帮我代码审查",
        ),
        weak=("审查", "评审", "review", "代码审查", "代码评审"),
        excludes=("如何", "怎么", "是什么", "什么是", "有哪些步骤"),
    ),
)


@dataclass(frozen=True)
class IntentSpec:
    """给分类模型看的意图说明和场景示例。"""

    intent: str
    summary: str
    examples: tuple[str, ...]


# LLM 可判定的意图全集；每轮还会再按 PR 状态裁候选。
_INTENT_SPECS: tuple[IntentSpec, ...] = (
    IntentSpec(
        "skill-manager",
        "讨论、解释和分析 Skill 本身，包括设计、用法、触发、加载、排障，"
        "以及检查、规划、安装或验证该 Skill 所需的 CLI、包和其他依赖。"
        "创建、更新（含包内脚本或资源）、删除、分配、预览、试跑和发布也归此意图。"
        "仅查询已发布技能的目录、版本、已保存内容或角色绑定归 qa。"
        "明确要求修改平台的加载器、分类器或业务仓库源码归 coding。",
        (
            "把刚才的发布流程创建成 Skill",
            "把 release-notes 分配给 coder",
            "删除平台技能 release-notes",
            "这个 Skill 为什么没有触发？",
            "先分析这个 Skill 的 Agent Reach CLI 怎么安装",
            "把这个 Skill 需要的 CLI 装在当前沙箱里验证一下",
            "修改这个 Skill 包里的 scripts/render.py",
            "上一轮预览技能草稿后，本轮回复：确认，给 planner 试跑",
        ),
    ),
    # plan 意图由独立 Plan 管理方案。
    IntentSpec(
        "plan",
        "由独立 Plan 处理方案本身的增删改查（都还没动代码）："
        "出方案 —— 要计划 / 设计 / 步骤；"
        "查方案 —— 最新的是哪一份、某份方案的正文与步骤、某一步写了什么、"
        "任务/计划完成了多少；"
        "改方案 —— 改正文 / 改标题 / 换步骤、修掉方案里的乱码、过时或重复的内容；"
        "删方案 —— 删掉 / 作废某一份方案；只重置失败方案或先重置、稍后再确认实施也归 plan。"
        "当前轮明确要求实施或重跑步骤归 coding。",
        (
            "给我出一个修复方案，先别动手",
            "把方案 #10 的第 2 步验收标准改一下",
            "方案 #10 现在完成多少了？",
            "重置失败的方案 #10",
            "先重置方案 #10，等我确认后再重新执行",
            "上一轮助手问「要把方案正文的乱码修一下吗？」→ 本轮「修复吧」",
        ),
    ),
    # 2026-10-20 用户口径：**需求讨论归 qa**。句子里带功能名词、在补需求、在问「这样做
    # 行不行」，都不是 coding —— coding 的判据是有没有让动手。
    IntentSpec(
        "coding",
        "明确要求实施方案、改变方案执行状态、修改目标仓库、Git 状态或交付状态。"
        "包括增删改源码、测试、文档、配置和依赖，移动或重命名文件，执行格式化修复，"
        "创建或切换任务分支，提交、推送、撤销变更；纯 Git 操作同样属于 coding。"
        "按方案重试、续跑、逐步实施或回写验收，以及创建或关闭 PR、"
        "回复已有 PR 评论、修复审查问题，都归 coding。",
        (
            "方案重置下，然后重新执行",
            "按方案 #10 重跑第 2 步，完成后回写验收",
            "先跑测试定位问题，然后修复失败项",
            "上一轮助手问「现在开始实施方案 #10 吗？」→ 本轮「继续吧」",
        ),
    ),
    IntentSpec(
        "review",
        "明确要求对代码改动做审查，交付有证据的问题、风险与审查结论。目标可以是当前工作区、"
        "当前分支的 diff 或指定 PR。要求先审查等确认再修，或审查后把结论发到 PR，仍归 review。"
        "只查询 PR 状态或已有评论归 qa。",
        (
            "审查当前 diff，列出问题和证据",
            "审查 PR #42，等我确认后再修",
            "把本轮代码审查结论发到 PR #42",
        ),
    ),
    # qa 合并原 analysis：所有只读问答、解释、排查、仓库现状查询都归这里。
    IntentSpec(
        "qa",
        "问答、需求讨论、解释和排查。为回答问题而查日志、测连通性、"
        "运行现有测试、构建或临时探针以获取证据，也归 qa。"
        "按方案推进实施或更新执行状态归 coding；查询方案正文、步骤内容和进度归 plan。",
        (
            "跑一下当前测试，确认超时能不能复现",
            "验证这个地址能否访问，解释连接失败的原因",
            "为什么方案 #10 上次执行失败？",
            "先查一下失败原因，等我确认后再重新执行方案",
            "先不要重置方案，只核对已完成的步骤是否仍有证据",
        ),
    ),
)

_LLM_INTENTS: frozenset[str] = frozenset(spec.intent for spec in _INTENT_SPECS)

# 判定来源，写进日志与业务记录，用于事后核对准确率：
# keyword = 强口令直通；jev = JEV 判定；llm = 大模型判定；clarify = 转 qa 意图澄清
SOURCE_KEYWORD = "keyword"
SOURCE_JEV = "jev"
SOURCE_LLM = "llm"
SOURCE_CLARIFY = "clarify"
SOURCE_CLARIFY_CHOICE = "clarification_choice"
SOURCE_STATE = "state"


@dataclass(frozen=True)
class IntentDecision:
    """一次判定的结果：意图 + 来源 + 理由（理由只进日志）。"""

    intent: str
    source: str
    reason: str = ""
    #: 判定器给的置信度（JEV 的 ``ChoiceAnswer.confidence``，0~1）；强口令
    #: 没有这个概念，留 ``None``。
    confidence: float | None = None
    #: 低置信度时的候选（意图, 概率），按可能性从高到低；只用于 qa 的澄清追问。
    candidates: tuple[tuple[str, float], ...] = ()
    #: 本轮是否转成 qa、先向用户确认意图。
    needs_clarification: bool = False


def should_clarify(decision: IntentDecision, threshold: float) -> bool:
    """低置信度是否转 qa 澄清；口令/关键字没有可信置信度，不进这条。"""
    if threshold <= 0 or decision.confidence is None:
        return False
    return decision.source in {SOURCE_JEV, SOURCE_LLM} and decision.confidence < threshold


def clarification_decision(
        decision: IntentDecision, threshold: float
) -> IntentDecision | None:
    """低置信度 → qa 澄清决策；不需要澄清返回 ``None``。"""
    if decision.needs_clarification:
        return decision
    if not should_clarify(decision, threshold):
        return None
    confidence = float(decision.confidence or 0.0)
    return IntentDecision(
        "qa",
        SOURCE_CLARIFY,
        f"置信度低（{confidence:.2f}），先向用户确认意图",
        confidence=confidence,
        candidates=decision.candidates,
        needs_clarification=True,
    )


def clarification_from_failure(reason: str) -> IntentDecision:
    """分类器无法给出可靠意图时，交给 qa 做意图澄清。"""
    return IntentDecision(
        "qa",
        SOURCE_CLARIFY,
        reason,
        needs_clarification=True,
    )


# 否定语境：口令被否定就不算口令 ——「先不要动手改代码」不是在让你动手改。
_NEGATORS: tuple[str, ...] = ("不", "无", "别", "勿", "甭", "毋", "莫", "免")
_NEGATION_WINDOW = 4
_PLAN_REFERENCE = r"(?:当前|这[个份]|该|失败的?)?方案(?:[ \t]*#?[1-9][0-9]{0,17})?"
_AFTER_APPROVAL = re.compile(
    r"(?:等|待)(?:我|用户)?(?:确认|同意|批准)(?:以后|后)?[ \t，,]*再[ \t]*"
    rf"(?:按{_PLAN_REFERENCE}[ \t]*)?"
    r"(?:动手|修|改|做|实施|重新执行|继续执行|执行|重置|重试|重跑|续跑)"
)
# 纯 Git 口令用全句匹配。带提问、引用或未确认要求的自然语言交由意图模型判断。
_DIRECT_GIT_COMMAND = re.compile(
    r"(?:请(?:帮我)?|帮我)?\s*(?:"
    r"(?:把当前改动)?提交(?:当前改动|并推送)?|推送当前分支|同步(?:仓库|代码)|"
    r"关闭\s*pr\s*#?[0-9]+|"
    r"只提交[，,]\s*(?:不要|别)推送|"
    r"(?:创建|新建|切换到)\s*分支\s+`?[a-z0-9][a-z0-9._/-]*`?"
    r")[。！!]*"
)


# 方案执行口令也要求整句匹配，避免用「重置」或「执行」误判询问和讨论。
_PLAN_EXECUTION_ACTION = r"(?:重试|重跑|续跑|重新执行|继续执行)"
_PLAN_STEP_REFERENCE = r"(?:失败步骤|第[ \t]*[0-9一二三四五六七八九十]+[ \t]*步)"
_PLAN_COMMAND_PREFIX = r"(?:请(?:帮我)?|帮我)?[ \t]*(?:先[ \t]*)?"
_PLAN_RESET_ACTION = (
    rf"(?:重置(?:一下)?[ \t]*{_PLAN_REFERENCE}|(?:把[ \t]*)?{_PLAN_REFERENCE}[ \t]*重置)"
    r"(?:一下|下)?"
)
_PLAN_CONTINUE = (
    rf"[ \t]*[，,]?[ \t]*(?:然后(?:再)?|再|并)[ \t]*"
    rf"(?:重新执行|继续执行|执行|实施|续跑)(?:[ \t]*{_PLAN_REFERENCE})?"
)
_DIRECT_PLAN_RESET = re.compile(
    rf"{_PLAN_COMMAND_PREFIX}(?:只|仅)?{_PLAN_RESET_ACTION}[ \t]*(?:吧|即可)?[。！!]*"
)
_DIRECT_PLAN_COMMAND = re.compile(
    rf"{_PLAN_COMMAND_PREFIX}(?:{_PLAN_RESET_ACTION}{_PLAN_CONTINUE}"
    rf"|(?:{_PLAN_EXECUTION_ACTION}[ \t]*{_PLAN_REFERENCE}"
    rf"|(?:把[ \t]*)?{_PLAN_REFERENCE}[ \t]*{_PLAN_EXECUTION_ACTION}"
    rf"|(?:重试|重跑)[ \t]*{_PLAN_STEP_REFERENCE}"
    rf"|按{_PLAN_REFERENCE}[ \t]*(?:执行|实施|重试|重跑)(?:[ \t]*{_PLAN_STEP_REFERENCE})?)"
    rf"(?:一下|下)?(?:{_PLAN_CONTINUE})?)"
    r"[ \t]*(?:吧|即可)?[。！!]*"
)


def _hit(text: str, word: str) -> bool:
    """``word`` 是否在**非否定**的位置出现过（``text`` 需已 lower）。

    只看关键词前紧邻的一小段：窗口开大容易把「不要动 A，动手改 B」这种真指令也吞掉。
    真被吞掉也不可怕 —— 退回 LLM 判定本来就是自然措辞该走的那条路（词表只管口令）。
    """
    start = 0
    while (at := text.find(word, start)) != -1:
        if not any(n in text[max(0, at - _NEGATION_WINDOW): at] for n in _NEGATORS):
            return True
        start = at + 1
    return False


_SKILL_OBJECT = re.compile(
    r"(?<![a-z0-9_-])skills?(?![a-z0-9_-])|技能|skill\.md",
    re.IGNORECASE,
)
_SKILL_OPERATION = re.compile(
    r"讨论|分析|排查|解释|怎么|如何|为什么|是什么|安装|依赖|触发|用法|"
    r"修改|更新|修正|设计|脚本|资源|草稿|试跑|发布|分配|删除|创建"
)
_SKILL_PLATFORM_CODE = re.compile(
    r"(?:修改|修复|改动|实现|重构|更新|改一下|帮我改|改).{0,35}"
    r"(?:src/ai_coding_harness/|skills/runtime\.py|平台.{0,12}(?:加载器|分类器)|"
    r"(?:意图分类器|加载器|分类器).{0,8}(?:实现|源码|代码))"
)


def match_strong(
        message: str, *, allowed_intents: Sequence[str] | None = None
) -> str | None:
    """口令级命中 → 意图；没命中 → None。

    被否定的口令不算命中（见 ``_hit``）——「先不要动手改代码」本来是在**叫停**，
    不认否定就会命中 ``动手改`` 与 ``改代码``，一路判成 coding。
    """
    allowed = set(allowed_intents or TASK_TYPES)
    text = message.strip().lower()
    if approval := _AFTER_APPROVAL.search(text):
        text = text[:approval.start()].rstrip(" \t，,")
    platform_edit = _SKILL_PLATFORM_CODE.search(text)
    if platform_edit and "coding" in allowed:
        prefix = text[max(0, platform_edit.start() - _NEGATION_WINDOW):platform_edit.start()]
        if not any(word in prefix for word in (*_NEGATORS, "怎么", "如何")):
            return "coding"
    if "qa" in allowed and (
        re.fullmatch(
            r"(?:请|帮我)?(?:查看|列出|查询|看看)(?:一下)?(?:所有|已发布的?|平台)?"
            r"\s*(?:(?:skills?|技能)(?:\s+[a-z0-9-]+)?|[a-z0-9-]+\s+(?:skills?|技能))[。！!？?]?",
            text,
        )
        or (
            _SKILL_OBJECT.search(text)
            and re.fullmatch(r"[^，,；;。！？?]*(?:绑定了哪些角色|绑定了哪些智能体|"
                            r"当前是哪一版|有哪些已发布版本)[。！!？?]?", text)
            and not re.search(r"修改|更新|调整|删除|取消|重新", text)
        )
    ):
        return "qa"
    if not message.rstrip().endswith(("?", "？")):
        if "skill-manager" in allowed and re.fullmatch(
            r"(?:请|帮我)?把\s*(?:skill\s+)?[a-z0-9-]+\s*分配给\s*"
            r"(?:qa|planner|coder|reviewer|orchestrate)[。！!]?",
            text,
        ):
            return "skill-manager"
        if _DIRECT_PLAN_RESET.fullmatch(text):
            return "plan" if "plan" in allowed else None
        if "coding" in allowed and _DIRECT_PLAN_COMMAND.fullmatch(text):
            return "coding"
    if "skill-manager" in allowed and _SKILL_OBJECT.search(text) and _SKILL_OPERATION.search(text):
        return "skill-manager"
    for rule in _RULES:
        if rule.intent not in allowed:
            continue
        if any(e.lower() in text for e in rule.excludes):
            continue
        if any(_hit(text, word) for word in rule.strong):
            if rule.intent == "review" and "coding" in allowed and any(
                _hit(text, word) for word in ("并修复", "然后修复", "同时修复", "顺便修复")
            ):
                return "coding"
            return rule.intent
    if "coding" in allowed and _DIRECT_GIT_COMMAND.fullmatch(text.strip()):
        return "coding"
    return None


def weak_hints(message: str) -> list[str]:
    """命中的弱关键字（形如 ``coding(实现)``），只作提示与兜底，不单独定案。"""
    text = message.lower()
    hints: list[str] = []
    for rule in _RULES:
        if any(e.lower() in text for e in rule.excludes):
            continue
        hit = [word for word in rule.weak if word in text]
        if hit:
            hints.append(f"{rule.intent}({', '.join(hit)})")
    return hints


# -- LLM 判定 ---------------------------------------------------------------

# 判定要点。分类模型栽得最多的就是「句子里出现功能名词就判 coding」——「请给这个仓库
# 出一个增加 GET /hello 接口的方案，先不要动手改代码」被判成了 coding。光列意图说明
# 治不了它（coding 的说明里本来就写着「写、改」），得把分界写成规则：看这一轮要的
# 交付物，不看提到了什么功能。
_BOUNDARY: tuple[str, ...] = (
    "判定要点：",
    (
        "- plan 与 coding 的分界，看这一轮用户要的是什么，不看句子里提到了什么功能："
        "要一份步骤或方案是 plan，要一个改动结果是 coding。提到了要做什么功能，不改变这个判断。"
    ),
    (
        "- plan 的常见说法：出一个…方案、帮我规划一下、先说怎么做、列个步骤、"
        "先不要动手改代码、按这个思路给个设计。"
    ),
    (
        # 2026-10-20 用户口径：方案设计与方案讨论都归 plan（不等到「出方案」这种口令）
        "- 方案设计 / 方案讨论也归 plan：比较几种做法、这个方案行不行、这一步该怎么落地、"
        "先把思路说清楚 —— 只要这一轮要的是**思路**而不是改动结果，就是 plan。"
    ),
    (
        # 2026-10-20 用户口径：需求讨论从 coding 里挪出来，归 qa
        "- 需求讨论与 coding 的分界：用户只是在**说需求**（补充条件、改口径、问「这样做行不行」"
        "「还能不能再加一个」「先做成 X 那样」）是 qa；明确要求执行仓库变更或交付操作是 coding。"
        "判据只有一条：这一轮有没有下达动手指令，不看句子里提到了多少功能。"
    ),
    (
        "- 按操作的目的区分 qa 和 coding。为了分析或验证而查日志、测连通性、运行测试、构建"
        "或临时探针，归 qa。为实施方案而操作工作区、推进步骤、回写验收或改变方案执行状态，"
        "归 coding。用户只授权先验证、后续操作等待确认时，按当前授权的动作分类。"
    ),
    (
        "- plan 管的是**方案这个对象本身**，增删改查都归它：出方案（要计划 / 设计 / 步骤）、"
        "查方案（最新的是哪一份、某份方案的正文与步骤）、改方案（改正文 / 标题 / 步骤、修掉乱码"
        "或过时内容）、删方案（删掉 / 作废某一份）。只重置失败方案，或先重置并等待后续实施确认，归 plan。"
        "本轮明确要求重试、续跑、重新执行或回写执行状态归 coding。查仓库文件、PR 或提交归 qa。"
    ),
    (
        "- coding 的常见说法：按这个方案做、把目录移到 docs/、把当前改动提交并推送、"
        "新建分支 feature/x、关闭 PR #42。只问当前分支、未提交改动或怎么撤销提交时归 qa；"
        "要求先给目录迁移方案时归 plan。"
    ),
    (
        "- 文档写入的分界：用户明确让你写 / 补 / 修改 / 更新 README、AGENTS.md、docs 下的"
        "技术文档，交付物是仓库里的文档改动时，属于 coding（后续可走纯文档直做）；只是在讨论"
        "文档要写什么、怎么组织、先列提纲，仍分别归 qa / plan。"
    ),
    (
        "- 一般功能解释、排查和已有数据查询归 qa。Skill 的讨论、分析和依赖准备归 skill-manager。"
        "仅查询已发布 Skill 的目录、版本、内容或绑定结果归 qa。"
        "改 Skill 包内文件归 skill-manager，修改平台加载实现或业务仓库源码归 coding。"
        "查询方案正文、步骤和任务完成度归 plan。分析某次执行为什么失败或停住归 qa。"
    ),
    (
        "- 审查的分界：本轮只要对 diff 或 PR 的审查结论，或把本轮审查结论发布到 PR，归 review。"
        "明确授权审查并修复、按审查意见改代码，归 coding。等待用户批准后再修仍归 review。"
        "查询已有审查意见或询问审查如何进行，归 qa。"
    ),
    (
        "- 用户说「继续 / 接着 / 修正 / 纠正 / 重来 / 再试一次」时，按**未完成轮次**处理："
        "沿用上一轮的可执行意图，不要新开一个无关形态。"
    ),
    (
        "- 对上一轮动作的追问（「你为什么不派 coder」「上一轮不是 coding 吗」"
        "「为什么没改代码」）不是新的分析任务：先看上一轮判定与回复，判断用户是要继续 /"
        "纠正上一轮动作，还是只要解释；**不要仅因为出现「为什么」就判 analysis**。"
    ),
)

#: 助手上一轮回复的**末尾节选**长度（字符）：判定要的是「上一轮问了你什么」，
#: 那句反问几乎总在末尾，所以取尾部而不是开头（记录的 summary 是前 200 字，正好会切掉它）。
PREVIOUS_REPLY_CHARS = 300

#: 读库时的余量：多读一段，好在句末标点处切开，尽量不留半句。
PREVIOUS_REPLY_SLACK = 100

#: 两轮对话里助手消息的首尾保留长度（用户消息保留全文）。
DIALOGUE_HEAD_CHARS = 200
DIALOGUE_TAIL_CHARS = 300


def tail_excerpt(text: str, *, chars: int = PREVIOUS_REPLY_CHARS) -> str:
    """取末尾 ``chars`` 字左右的一段，尽量从**句末标点之后**开始（不留半句）。

    只在开头那一小段里找句末标点（最多丢 ``PREVIOUS_REPLY_SLACK`` 字）：找得到就从那儿
    重新开始，找不到就原样用 —— 一整段没有标点的长句，切掉它只会把要说的话也切没。
    """
    text = text.strip()
    if len(text) <= chars:
        return text
    window = text[-(chars + PREVIOUS_REPLY_SLACK):]
    cut = -1
    for index, char in enumerate(window[:PREVIOUS_REPLY_SLACK]):
        if char in "。！？!?\n":
            cut = index
    return window[cut + 1:].strip() if cut >= 0 else window[-chars:]


def head_tail_excerpt(
        text: str,
        *,
        head: int = DIALOGUE_HEAD_CHARS,
        tail: int = DIALOGUE_TAIL_CHARS,
) -> str:
    """助手消息截断：前留 ``head`` 字、后留 ``tail`` 字，中间用省略号。

    用户消息要全文；助手消息通常很长，但“上一轮问了什么/结论是什么”往往在开头与
    末尾，取首尾比只取尾部更不容易丢指代。
    """
    text = text.strip()
    if len(text) <= head + tail:
        return text
    return f"{text[:head]}\n…（中间省略）…\n{text[-tail:]}"


def _normalise_allowed(allowed_intents: Sequence[str] | None) -> tuple[str, ...]:
    known = {spec.intent for spec in _INTENT_SPECS}
    if not allowed_intents:
        return tuple(spec.intent for spec in _INTENT_SPECS)
    result = tuple(item for item in allowed_intents if item in known)
    return result or tuple(spec.intent for spec in _INTENT_SPECS)


def _system_prompt(
        allowed_intents: Sequence[str] | None = None,
        *,
        repo_state: str | None = None,
) -> str:
    allowed = set(_normalise_allowed(allowed_intents))
    specs = tuple(spec for spec in _INTENT_SPECS if spec.intent in allowed)
    lines = ["你是任务意图分类器，判断用户最新一条消息属于哪一类。", ""]
    if repo_state:
        lines += [f"当前仓库状态：{repo_state}", ""]
    lines.extend(f"- {spec.intent}：{spec.summary}" for spec in specs)
    lines += ["", *_BOUNDARY, "", "分类示例："]
    for spec in specs:
        examples = "；".join(f"「{example}」" for example in spec.examples)
        lines.append(f"- {spec.intent}：{examples}")
    options = " / ".join(spec.intent for spec in specs)
    lines += [
        "",
        # 2026-10-12 实测：用户在回答助手上一轮的反问时只回一句「修复吧」，那一刻的
        # 指代对象（「要不要我把方案正文修复一遍？」）不在这一句里 —— 只看字面会判成 coding。
        (
            "若本轮消息只是一个很短的肯定 / 否定 / 指代（如「修复吧」「好的」「来吧」「继续」），"
            "它很可能是在**回答助手上一轮的那个问题** —— 按那个问题所指的动作归类，"
            "如明确指向更早的方案或动作，回看最近一次提到它的对话。"
        ),
        "第一行的意图必须和理由一致。",
        "只输出四行，不要 Markdown、不要额外解释：",
        f"第一行：一个词（{options}）",
        "第二行：置信度（0~1 的小数，保留两位；拿不准可以低于 0.55）",
        (
            "第三行：候选（最多 3 个，按可能性从高到低，格式 `plan 0.42, coding 0.31`；"
            "拿不准就写 `-`）"
        ),
        "第四行：不超过 20 字的理由",
    ]
    return "\n".join(lines)


def _user_prompt(
        message: str,
        history: Sequence[str],
        hints: Sequence[str],
        previous_reply: str | None = None,
        previous_intent: str | None = None,
        dialogue: Sequence[Mapping[str, str]] = (),
        repo_state: str | None = None,
) -> str:
    parts: list[str] = []
    if repo_state:
        parts.append(f"当前仓库状态：{repo_state}")
    if previous_intent:
        parts.append(
            f"上一轮判定：{previous_intent}\n"
            "用上一轮判定和对话理解指代，再按本轮请求的动作分类。"
        )
    if dialogue:
        lines = [
            (
                "最近的完整用户轮次，以及窗口内的中断消息"
                "（由远及近，以下正文未截断）："
            )
        ]
        for turn in dialogue:
            role = {
                "user": "用户",
                "assistant": "助手",
                "assistant_interrupted": "助手（本轮中断，以下为已产生内容）",
                "plan": "方案",
            }.get(str(turn.get("role") or ""), "记录")
            lines.append(f"[{role}] {turn.get('content', '')}")
        parts.append("\n".join(lines))
    else:
        if history:
            recent = "\n".join(f"- {item}" for item in history)
            parts.append(f"最近几条用户消息（由远及近）：\n{recent}")
        if previous_reply:
            # 老调用方只给尾部节选；「修复吧」这类短句的指代对象就在这里
            parts.append(f"助手上一轮回复（末尾节选）：\n{previous_reply}")
    parts.append(f"本轮消息：{message}")
    if hints:
        # 关键字只作线索：命中它们的大多是泛指词（「实现」「功能」），所以明确打折
        parts.append(
            "关键字线索（自动匹配所得，可能不准，仅供参考）：" + "、".join(hints)
        )
    return "\n\n".join(parts)


def _reply_text(reply: Any) -> str:
    """取模型回复的正文（内容可能是字符串，也可能是内容块列表）。"""
    content = getattr(reply, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                chunks.append(block["text"])
        return "".join(chunks)
    return str(content)


@dataclass(frozen=True)
class ParsedReply:
    """大模型分类回复：意图 / 理由 / 自报置信度 / 候选（按概率降序）。"""

    intent: str
    reason: str = ""
    confidence: float | None = None
    candidates: tuple[tuple[str, float], ...] = ()


def _parse_confidence(text: str) -> float | None:
    """解析 0~1 的置信度；兼容 ``72%``。不合法返回 ``None``（按旧两行格式处理）。"""
    token = text.strip()
    percent = token.endswith("%")
    try:
        value = float(token.rstrip("%").strip())
    except ValueError:
        return None
    if percent:
        value /= 100.0
    return value if 0.0 <= value <= 1.0 else None


def _parse_candidates(
        text: str, *, allowed_intents: Sequence[str] | None = None
) -> tuple[tuple[str, float], ...]:
    """解析 ``plan 0.42, coding 0.31``；只认词表里的意图，去重后取前 3。"""
    allowed = set(_normalise_allowed(allowed_intents))
    best: dict[str, float] = {}
    for name, raw in re.findall(r"([a-z_]+)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)", text.lower()):
        if name not in allowed:
            continue
        value = float(raw)
        if 0.0 <= value <= 1.0:
            best[name] = max(best.get(name, 0.0), value)
    return tuple(sorted(best.items(), key=lambda item: item[1], reverse=True)[:3])


def parse_reply(
        text: str, *, allowed_intents: Sequence[str] | None = None
) -> ParsedReply | None:
    """解析大模型分类回复；首词不在清单里则返回 None。

    兼容两种格式：

    * 新四行：意图 / 置信度 / 候选 / 理由；
    * 旧两行：意图 / 理由（第二行不是 0~1 的数字时按旧格式处理）。
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    intent = lines[0].strip("`。.：:　 ").lower()
    allowed = set(_normalise_allowed(allowed_intents))
    if intent not in allowed:
        return None
    if len(lines) == 1:
        return ParsedReply(intent)
    confidence = _parse_confidence(lines[1])
    if confidence is None:
        return ParsedReply(intent, lines[1][:60])
    candidates: tuple[tuple[str, float], ...] = ()
    reason = ""
    if len(lines) > 2:
        candidates = _parse_candidates(lines[2], allowed_intents=allowed_intents)
        if candidates or lines[2].strip() in {"-", "无", "none", "n/a"}:
            reason = lines[3][:60] if len(lines) > 3 else ""
        else:
            reason = lines[2][:60]
    return ParsedReply(intent, reason, confidence, candidates)


# --------------------------------------------------------------------------- JEV 判定


#: 兼容三种返回：旧的 ``(意图, 理由, 置信度)`` 与新的「再带候选」四元组。
JevDecision = (
        tuple[str, str, float | None]
        | tuple[str, str, float | None, tuple[tuple[str, float], ...]]
)


class IntentDecider(Protocol):
    """判定器：判得出来给 ``(意图, 理由, 置信度)``，判不出来给 ``None``（交给下一关）。"""

    async def decide(
            self,
            message: str,
            *,
            history: Sequence[str] = (),
            hints: Sequence[str] = (),
            usage: dict[str, int] | None = None,
            previous_reply: str | None = None,
            previous_intent: str | None = None,
            dialogue: Sequence[Mapping[str, str]] = (),
            allowed_intents: Sequence[str] | None = None,
            repo_state: str | None = None,
    ) -> JevDecision | None: ...


class JevDecider:
    """用 JEV（SystemOne）判意图；``Choice`` 的候选覆盖全部真实意图。

    ``Choice(instructions=…, criteria={标签: 描述})`` 拿回 ``.choice`` / ``.confidence`` /
    ``.probabilities`` —— 置信度与各候选概率都进日志，比大模型自述的一句理由更硬。

    ``instructions`` 直接复用 ``_system_prompt()``：JEV 那关与大模型那关判的必须是同一件事，
    口径一漂就会出现「换个模型结论就变」，事后从日志里也看不出是哪一层判的。

    **任何失败都只是「这一关判不出来」**：没配、超时、报错、回了认不出的标签，一律返回
    ``None`` 交给 qa 意图澄清，绝不打断这一轮对话。

    SDK（``typesafe-sdk``）**在构造时才 import**：没装这个包的部署不该因此起不来 ——
    与 ``tools/web_search.py`` 里那几处懒加载同一个理由。
    """

    def __init__(
            self,
            *,
            api_key: str,
            base_url: str = "",
            model: str = "",
            timeout: float = 10.0,
    ) -> None:
        from typesafe_sdk import AsyncTypeSafeClient, Choice, RetryPolicy

        self._timeout = timeout
        self._choice_cls = Choice
        self._client = AsyncTypeSafeClient(
            api_key=api_key,
            base_url=base_url or None,
            model=model or None,
            timeout=timeout,
            # ztoken's SystemOne gateway does not decode SDK zstd bodies. The
            # real classifier prompt is >1 KiB, so leaving SDK default enabled
            # turns valid JSON into an opaque request and the gateway reports
            # "missing model / invalid JSON".
            compression=False,
            # 偶发 5xx/429 让 SDK 自己重试一次；整体超时仍由 timeout 兜住
            retry=RetryPolicy(max_retries=1),
        )

    async def decide(
            self,
            message: str,
            *,
            history: Sequence[str] = (),
            hints: Sequence[str] = (),
            usage: dict[str, int] | None = None,
            previous_reply: str | None = None,
            previous_intent: str | None = None,
            dialogue: Sequence[Mapping[str, str]] = (),
            allowed_intents: Sequence[str] | None = None,
            repo_state: str | None = None,
    ) -> tuple[str, str, float | None, tuple[tuple[str, float], ...]] | None:
        allowed = set(_normalise_allowed(allowed_intents))
        question = self._choice_cls(
            instructions=_system_prompt(allowed_intents, repo_state=repo_state),
            criteria={
                spec.intent: spec.summary
                for spec in _INTENT_SPECS
                if spec.intent in allowed
            },
        )
        response = await self._client.system_one(
            state=_user_prompt(
                message,
                history,
                hints,
                previous_reply,
                previous_intent,
                dialogue,
                repo_state,
            ),
            questions={"intent": question},
            timeout=self._timeout,
        )
        # 请求成功就先把用量记下 —— 这一段之后还有解析与「认不出的标签」，那些路径会
        # 返回 None 交给下一关，但**这次调用是真的花了钱**，不能因为判定没结论就漏账。
        _record_usage(usage, getattr(response, "usage", None))
        answer = response.answers.get("intent")
        choice = str(getattr(answer, "choice", "") or "")
        if choice not in allowed:
            # 认不出的标签（服务端换了词、SDK 加了新原语）：不猜，交给下一关
            logger.warning("JEV 返回了认不出的意图：%r", choice)
            return None
        confidence = float(getattr(answer, "confidence", 0.0) or 0.0)
        probabilities = getattr(answer, "probabilities", None) or {}
        candidates = tuple(
            sorted(
                (
                    (str(name), float(value))
                    for name, value in probabilities.items()
                    if str(name) in allowed
                ),
                key=lambda item: item[1],
                reverse=True,
            )[:3]
        )
        runner_up = sorted(
            ((float(value), name) for name, value in probabilities.items() if name != choice),
            reverse=True,
        )[:1]
        reason = f"p={confidence:.2f}"
        if runner_up:
            reason += f" 次高 {runner_up[0][1]}={runner_up[0][0]:.2f}"
        response_usage = getattr(response, "usage", None)
        logger.info(
            "JEV 判定：intent=%s %s model=%s tokens=%s/%s",
            choice,
            reason,
            getattr(response, "model", "-"),
            getattr(response_usage, "input_tokens", None),
            getattr(response_usage, "output_tokens", None),
        )
        return choice, reason, confidence, candidates

    async def aclose(self) -> None:
        """释放底层 HTTP 客户端（进程退出时调）。"""
        await self._client.aclose()


def build_jev_decider(settings: Any, *, user_id: int | None = None) -> JevDecider | None:
    """按配置造 JEV 判定器；没启用 / 没配齐 / 装不上 SDK 时返回 ``None``（跳过这一关）。

    凭据来自界面上的「意图识别（JEV）」那一行（2026-10-15 起 ``TYPESAFE_*`` 三个 .env 键
    作废）：**地址与 key 两样都要**才认为这一侧可用 —— 只填了 key 会打到 SDK 的默认地址上，
    那多半不是用户想连的那家（踩过一次：默认地址与自建网关不是一回事）。

    构造失败**不让服务起不来**：JEV 只是二选一里的一侧，缺了它转 qa 意图澄清。
    """
    if not getattr(settings, "intent_jev_enabled", False):
        return None
    from ai_coding_harness.agent.llm import model_rows_for

    row = model_rows_for(settings, user_id).get("jev")
    api_key = str(
        row.api_key if row is not None else getattr(settings, "typesafe_api_key", "") or ""
    )
    if not api_key:
        logger.info("「意图识别（JEV）」那一行没配 api_key，跳过 JEV")
        return None
    base_url = str(
        row.base_url if row is not None else getattr(settings, "typesafe_base_url", "") or ""
    )
    if not base_url:
        logger.info("「意图识别（JEV）」那一行没配 base_url，跳过 JEV")
        return None
    try:
        return JevDecider(
            api_key=api_key,
            base_url=base_url,
            model=str(
                row.model
                if row is not None
                else getattr(settings, "typesafe_model_name", "") or ""
            ),
            timeout=float(getattr(settings, "typesafe_timeout_seconds", 10.0)),
        )
    # 判定器缺一层不影响服务启动
    except Exception:
        logger.exception("JEV 判定器构建失败，意图判定跳过这一关")
        return None


def _record_usage(usage: dict[str, int] | None, raw: Any) -> None:
    """把一次判定的 token 用量并进调用方给的累加器（``usage`` 为 ``None`` 就不记）。

    两种形状都认：``usage_metadata``（LangChain 归一，``input_tokens``/``output_tokens``）
    与 SDK 原始对象（``input_tokens``/``output_tokens`` 属性，JEV 那侧是这种）。
    认不出来的**不记** —— 账上留空比记成 0 好，0 会让「没读到」看起来像「没花钱」。
    """
    if usage is None:
        return
    if isinstance(raw, dict):
        inp = raw.get("input_tokens", raw.get("prompt_tokens"))
        outp = raw.get("output_tokens", raw.get("completion_tokens"))
    else:
        inp = getattr(raw, "input_tokens", None)
        outp = getattr(raw, "output_tokens", None)
    if inp is None and outp is None:
        return
    usage["input"] = usage.get("input", 0) + int(inp or 0)
    usage["output"] = usage.get("output", 0) + int(outp or 0)
    usage["calls"] = usage.get("calls", 0) + 1


async def detect_intent(
        message: str,
        *,
        history: Sequence[str] = (),
        jev: IntentDecider | None = None,
        model: BaseChatModel | None = None,
        timeout: float = 5.0,
        force_llm: bool = False,
        usage: dict[str, int] | None = None,
        previous_reply: str | None = None,
        previous_intent: str | None = None,
        dialogue: Sequence[Mapping[str, str]] = (),
        mode: str = "jev",
        allowed_intents: Sequence[str] | None = None,
        repo_state: str | None = None,
) -> IntentDecision:
    """判定本轮意图。只认两关，失败就转 qa 意图澄清：

    * ``mode="jev"``：强口令 → JEV。
    * ``mode="llm"``：强口令 → 大模型。

    强口令未命中且选定判定器没配、超时、报错、返回非法标签时，不再用弱关键字
    猜一个意图，也不存在默认 ``coding``；统一返回 ``qa + needs_clarification``。

    ``force_llm=True``（``handoffTask`` 的重判）不看 ``mode``：重判要纠正的正是口令层，
    只能问大模型；模型不可用时同样转 qa 澄清，不猜意图。

    ``force_llm`` 跳过**口令直通**那一层，直接问模型（``interrupt`` 路径用）。
    智能体自述「这活我做不了」时，要纠正的往往正是口令层 —— 撞上口令就算定了案，
    而消息里的真实诉求是另一件事（2026-09-21 那次：一轮 ``execute git status`` 打转，
    口令层早早就把它钉成了 coding）。判定器不可用则来源标 ``clarify``，调用方能据此
    拒绝把一次失败的“重判”当成成功交接（见 ``tools/handoff.py``）。

    ``usage`` 是调用方给的累加器（``{"input":…, "output":…}``）：判定本身也要花 token，
    而且花的是**另一个模型**，所以由调用方决定要不要单独归一类（见 ``_record_usage``）。
    不传就不记 —— 判定不该因为记账与否改变行为。

    ``previous_reply`` 是助手上一轮回复的末尾节选（见 ``tail_excerpt``）：用户回一句
    「修复吧」时，指代对象只在上一轮那句反问里 —— 两条判定路径（JEV / 大模型）共用同一个
    提示词，所以两处一起看到它。不传就是不带（老行为）。

    ``previous_intent`` 是上一轮的判定结果：对「你为什么不派 coder」「上一轮不是 coding
    吗」这类**追问**，它比字面里的「为什么」可靠得多。两条判定路径同样共用。

    ``dialogue`` 是调用方按配置提供的最近完整轮次，外加窗口内的中断消息；用户、助手和
    方案引用会保留，主动中断的助手记录会明确标记。
    """
    candidates_allowed = _normalise_allowed(allowed_intents)
    if not force_llm:
        strong = match_strong(message, allowed_intents=candidates_allowed)
        if strong is None:
            # 不在候选里的强口令仍要保留下来交给状态闸门，不能静默降级成别的意图。
            strong = match_strong(message, allowed_intents=TASK_TYPES)
        if strong is not None:
            return IntentDecision(strong, SOURCE_KEYWORD, "命中口令关键字")
        if (
            previous_intent == "skill-manager" and "skill-manager" in candidates_allowed
            and re.fullmatch(
                r"(?:(?:确认|同意)(?:[，, ]*(?:继续试跑|给\s*(?:qa|planner|coder|reviewer|orchestrate)"
                r"(?:\s*试跑)?))?|(?:那|好[，, ]*)?(?:先|就|再|现在)?"
                r"(?:安装(?:一下|吧|试试)?|装上(?:试试|吧)?|试装一下))[。！!]?",
                message.strip().lower(),
            )
        ):
            return IntentDecision("skill-manager", SOURCE_KEYWORD, "续接技能管理请求")

    hints = weak_hints(message)

    # JEV 那一关：只在「配置选了它」且不是重判时才走。
    # 严格二选一：选了 JEV 但没配齐 / 判不出来，直接转 qa 澄清，**不借大模型**。
    if mode == "jev" and not force_llm:
        if jev is not None:
            try:
                # 用量直接记进调用方给的累加器：判定花钱，且花在另一个模型上，所以由调用方
                # 决定怎么归类（见 ``_record_usage``）。JEV 自己不留账 —— 留一份实例上的
                # 副本没人读，还会跨轮累积。
                decided = await jev.decide(
                    message,
                    history=history,
                    hints=hints,
                    usage=usage,
                    previous_reply=previous_reply,
                    previous_intent=previous_intent,
                    dialogue=dialogue,
                    allowed_intents=candidates_allowed,
                    repo_state=repo_state,
                )
            except Exception as exc:  # noqa: BLE001 —— JEV 是外部服务
                logger.warning(
                    "JEV 判定失败（转 qa 意图澄清）：%s: %s",
                    type(exc).__name__,
                    exc,
                )
                return clarification_from_failure(
                    f"JEV 判定失败：{type(exc).__name__}: {exc}"
                )
            if decided is not None:
                intent, reason, confidence = decided[:3]
                candidates = decided[3] if len(decided) > 3 else ()
                return IntentDecision(
                    intent,
                    SOURCE_JEV,
                    reason,
                    confidence=confidence,
                    candidates=candidates,
                )
        return clarification_from_failure(
            "JEV 不可用或判不出可靠意图"
        )

    if model is not None:
        try:
            reply = await asyncio.wait_for(
                model.ainvoke(
                    [
                        SystemMessage(
                            content=_system_prompt(
                                candidates_allowed, repo_state=repo_state
                            )
                        ),
                        HumanMessage(
                            content=_user_prompt(
                                message,
                                history,
                                hints,
                                previous_reply,
                                previous_intent,
                                dialogue,
                                repo_state,
                            )
                        ),
                    ]
                ),
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001  # 分类失败绝不能打断本轮
            logger.warning(
                "大模型意图判定失败（转 qa 意图澄清）：model=%s timeout=%.2fs %s: %s",
                getattr(model, "model_name", "-"),
                timeout,
                type(exc).__name__,
                str(exc)[:500],
            )
            return clarification_from_failure(
                f"大模型意图判定失败：{type(exc).__name__}: {exc}"
            )
        _record_usage(usage, getattr(reply, "usage_metadata", None))
        parsed = parse_reply(
            _reply_text(reply), allowed_intents=candidates_allowed
        )
        if parsed is None:
            return clarification_from_failure(
                "大模型返回了无法识别的意图"
            )
        return IntentDecision(
            parsed.intent,
            SOURCE_LLM,
            parsed.reason,
            confidence=parsed.confidence,
            candidates=parsed.candidates,
        )

    # 没配大模型；或 ``force_llm`` 重判但没有可用模型。
    return clarification_from_failure(
        "重判没有可用模型" if force_llm else "没有可用的意图判定器"
    )
