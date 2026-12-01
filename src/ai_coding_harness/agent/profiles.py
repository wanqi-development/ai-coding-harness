"""按本轮意图装配 QA 或 Coding，并为 Coding 的规划阶段收窄可用能力。"""

from __future__ import annotations

from dataclasses import dataclass

# 主控形态名同时用于模型路由和工具装配。
QA_FORM = "qa"
ORCHESTRATE_FORM = "orchestrate"

# 子智能体的固定顺序（deepagents 会把清单写进 `task` 工具描述，顺序稳定便于对照）
_SUBAGENT_ORDER: tuple[str, ...] = ("planner", "coder", "reviewer")


@dataclass(frozen=True)
class AgentProfile:
    """主控形态、所挂子智能体及规划阶段标记。"""

    form: str
    subagents: tuple[str, ...] = ()
    planning_only: bool = False

# 键是**意图名**（与 ``server/intent.py`` 的 ``TASK_TYPES`` 同名），值才是形态
_PROFILES: dict[str, AgentProfile] = {
    # 问答：只读、自己答，产出只进回复
    "qa": AgentProfile(QA_FORM),
    # 方案意图使用同一个 Coding 主控，只装配规划所需的能力。
    "plan": AgentProfile(ORCHESTRATE_FORM, subagents=("planner",), planning_only=True),
    # 编码：全流程
    "coding": AgentProfile(ORCHESTRATE_FORM, subagents=_SUBAGENT_ORDER),
}

# 不知道用户要干什么时的兜底：少给能力的代价（这轮做不了）比多给更难挽回。
_FULL = _PROFILES["coding"]

# 有专属装配的意图。与 ``server/intent.py`` 的 ``TASK_TYPES`` 对表：新增意图若忘了
# 在这里登记，它会**静默**落到全量装配（挂着 create_pr 与三个子智能体）—— 正是本次
# 要去掉的那种误选。
PROFILED_INTENTS: frozenset[str] = frozenset(_PROFILES)


def profile_for(intent: str | None) -> AgentProfile:
    """取意图对应的 profile。

    未知意图按**全量**装配：不知道用户要干什么时，少给能力的代价（这轮做不了）比
    多给能力的代价（可能误用）更难挽回。

    所有写代码、审查 PR 和修复 PR 的工作都进入 coding 形态；主控根据 work task
    决定派 reviewer 还是 coder。
    """
    return _PROFILES.get(intent or "", _FULL)
