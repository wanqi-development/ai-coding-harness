"""Expose the skills assigned to the active agent role."""

from __future__ import annotations

from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.skills import (
    SkillMetadata,
    SkillsMiddleware,
    SkillsStateUpdate,
)

from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.core.skill_spec import SkillPackage
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.skills import load_package

_SKILL_PROMPT = """{skills_locations}## 本轮分配给当前角色的技能
{skills_list}{skills_load_warnings}

根据适用场景读取 SKILL.md，并按相对路径读取所需资源。执行技能脚本时调用 run_assigned_skill_script。"""


async def package_for_role(database: Database, role: str, name: str) -> SkillPackage | None:
    context = current_turn()
    if context is None:
        return None
    snapshot = context.skills
    async with snapshot.lock:
        version = snapshot.versions.get((role, name))
        if version is None:
            return None
        if version not in snapshot.packages:
            snapshot.packages[version] = await load_package(database, version)
        return snapshot.packages[version]


class RoleSkillsMiddleware(SkillsMiddleware, MiddlewareProvider):
    """Refresh the role catalog even when a previous turn checkpointed its metadata."""

    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.skill_role is not None and context.runtime.backend is not None

    @classmethod
    def build(cls, context: MiddlewareContext) -> RoleSkillsMiddleware:
        role = context.skill_role
        assert role is not None
        return cls(
            context.runtime.backend, context.settings.sandbox_skills_dir, role,
            database=context.services.database,
        )

    def __init__(
        self, backend: BackendProtocol, root: str, role: str, *, database: Database,
    ) -> None:
        super().__init__(backend=backend, sources=[root], system_prompt=_SKILL_PROMPT)
        self._role = role
        self._database = database

    def _get_backend(self, state, runtime, config):
        turn = getattr(runtime, "context", None)
        if not isinstance(turn, TurnContext):
            turn = current_turn()
        if isinstance(turn, TurnContext):
            return turn.runtime.backend
        return super()._get_backend(state, runtime, config)

    def _format_skills_locations(self) -> str:
        return ""

    def _format_skills_list(self, skills: list[SkillMetadata]) -> str:
        return super()._format_skills_list(skills) if skills else "当前没有可用技能。"

    async def abefore_agent(self, state, runtime, config) -> SkillsStateUpdate:
        turn = getattr(runtime, "context", None)
        if not isinstance(turn, TurnContext):
            turn = current_turn()
        managed = turn.skills.catalog.get(self._role, []) if isinstance(turn, TurnContext) else []
        return SkillsStateUpdate(skills_metadata=managed, skills_load_errors=[])

    def modify_request(self, request):
        # 恢复可能跳过 abefore_agent，不能继续展示 checkpoint 内已失效的技能。
        turn = getattr(request.runtime, "context", None)
        if not isinstance(turn, TurnContext):
            turn = current_turn()
        if isinstance(turn, TurnContext) and turn.skills.initialized:
            managed = turn.skills.catalog.get(self._role, [])
            if request.state.get("skills_metadata") != managed:
                request = request.override(state={**request.state, "skills_metadata": managed})
        return super().modify_request(request)
