"""按本轮意图装配 QA、Plan、Coding 和只读审查。"""

from __future__ import annotations

from dataclasses import dataclass

# 主控形态名同时用于模型路由和工具装配。
QA_FORM = "qa"
PLAN_FORM = "plan"
ORCHESTRATE_FORM = "orchestrate"

# 子智能体的固定顺序（deepagents 会把清单写进 `task` 工具描述，顺序稳定便于对照）
_SUBAGENT_ORDER: tuple[str, ...] = ("planner", "coder", "reviewer")


@dataclass(frozen=True)
class AgentProfile:
    """主控形态、所挂子智能体及本轮能力边界。"""

    form: str
    subagents: tuple[str, ...] = ()
    planning_only: bool = False
    review_only: bool = False

    @property
    def can_deliver(self) -> bool:
        return self.form == ORCHESTRATE_FORM and not (self.planning_only or self.review_only)

# 键是**意图名**（与 ``server/intent.py`` 的 ``TASK_TYPES`` 同名），值才是形态
_PROFILES: dict[str, AgentProfile] = {
    # 问答：只读、自己答，产出只进回复
    "qa": AgentProfile(QA_FORM),
    "plan": AgentProfile(PLAN_FORM, planning_only=True),
    "review": AgentProfile(ORCHESTRATE_FORM, subagents=("reviewer",), review_only=True),
    # 编码：全流程
    "coding": AgentProfile(ORCHESTRATE_FORM, subagents=_SUBAGENT_ORDER),
}

# 不知道用户要干什么时的兜底：少给能力的代价（这轮做不了）比多给更难挽回。
_FULL = _PROFILES["coding"]
_LEGACY_PLAN = AgentProfile(ORCHESTRATE_FORM, subagents=("planner",), planning_only=True)

# 有专属装配的意图。与 ``server/intent.py`` 的 ``TASK_TYPES`` 对表：新增意图若忘了
# 在这里登记，它会**静默**落到全量装配（挂着 create_pr 与三个子智能体）—— 正是本次
# 要去掉的那种误选。
PROFILED_INTENTS: frozenset[str] = frozenset(_PROFILES)


def profile_for(intent: str | None) -> AgentProfile:
    """取意图对应的 profile。

    未知意图按**全量**装配：不知道用户要干什么时，少给能力的代价（这轮做不了）比
    多给能力的代价（可能误用）更难挽回。

    Plan 独立处理方案，review 复用 Coding 主控并仅装配审查能力。
    """
    return _PROFILES.get(intent or "", _FULL)


def profile_for_resume(intent: str, agent_form: str | None) -> AgentProfile:
    """按发起审批时的拓扑恢复。早期 Plan 审批没有保存形态。"""
    if intent == PLAN_FORM and agent_form in (None, ORCHESTRATE_FORM):
        return _LEGACY_PLAN
    return profile_for(intent)
