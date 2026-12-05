"""Build the planner, coder, and reviewer subagent specs."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from deepagents.middleware.subagents import SubAgent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import BaseTool

from ai_coding_harness.agent.prompts import (
    CODER_PROMPT,
    PLANNER_PROMPT,
    REVIEW_TARGET_PROMPT,
    REVIEWER_PROMPT,
)

# 固定顺序（deepagents 会照此把清单写进 `task` 工具描述，顺序稳定便于对照）
_ROLES: dict[str, dict[str, str]] = {
    "planner": {
        "description": "制定分步骤实施方案（只出方案，不写代码、不提 PR）。需要规划实现方案时派给它。",
        "prompt": PLANNER_PROMPT,
    },
    "coder": {
        "description": "实施已确认的方案、修改文档或修复指定审查问题。按授权交付并回报验证结果。",
        "prompt": CODER_PROMPT,
    },
    "reviewer": {
        "description": "对本地 diff / PR diff 做只读审查，用 save_review 持久化版本化结论；PR 阶段再评论到 PR。",
        "prompt": REVIEWER_PROMPT,
    },
}

ROLE_NAMES: tuple[str, ...] = tuple(_ROLES)


def build_subagents(
    *,
    tools_by_role: Mapping[str, list[BaseTool]],
    model_for: Callable[[str], BaseChatModel],
    middleware_for: Callable[[str, BaseChatModel], list[AgentMiddleware]],
    review_only: bool = False,
    planner_skills_dir: str | None = None,
) -> list[SubAgent]:
    """Build the enabled roles and give each one its own middleware instances."""
    specs: list[SubAgent] = []
    for role, spec in _ROLES.items():
        if role not in tools_by_role:
            continue
        model = model_for(role)
        subagent: SubAgent = {
            "name": role,
            "description": spec["description"],
            "system_prompt": (
                spec["prompt"] + "\n\n" + REVIEW_TARGET_PROMPT
                if review_only and role == "reviewer"
                else spec["prompt"]
            ),
            "tools": list(tools_by_role[role]),
            "model": model,
            "middleware": middleware_for(role, model),
        }
        if role == "planner" and planner_skills_dir is not None:
            subagent["skills"] = [planner_skills_dir]
        specs.append(subagent)
    return specs
