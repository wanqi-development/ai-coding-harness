"""Materialize the active platform catalog and expose each role's assigned skills."""

from __future__ import annotations

from functools import partial
from typing import Any

from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.skills import (
    SkillMetadata,
    SkillsMiddleware,
    SkillsStateUpdate,
)

from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.agent.turn_context import current_turn
from ai_coding_harness.core.skill_spec import SkillDraft
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.skills import catalog, load_package
from ai_coding_harness.sandbox.skill_packages import materialize_package

_SKILL_PROMPT = """{skills_locations}## 本轮分配给当前角色的技能
{skills_list}{skills_load_warnings}

根据适用场景读取 SKILL.md，并按相对路径读取所需资源。执行技能脚本时调用 run_assigned_skill_script。"""


class TurnSkills:
    """Share one publication snapshot across the main agent and its subagents."""

    def __init__(
        self,
        database: Database,
        sandbox: Any,
        root: str,
        roles: set[str],
    ) -> None:
        self._database = database
        self._sandbox = sandbox
        self.root = root.rstrip("/")
        self._roles = roles
        self._standalone = SkillSnapshot()

    def _snapshot(self) -> SkillSnapshot:
        context = current_turn()
        return context.skills if context else self._standalone

    async def prepare(self) -> None:
        snapshot = self._snapshot()
        async with snapshot.lock:
            missing = self._roles.difference(snapshot.catalog)
            if missing:
                await self._materialize(snapshot, missing)

    async def for_role(self, role: str) -> list[SkillMetadata]:
        await self.prepare()
        return self.cached_for_role(role)

    def cached_for_role(self, role: str) -> list[SkillMetadata]:
        if role not in self._roles:
            return []
        return self._snapshot().catalog.get(role, [])

    async def package_for_role(self, role: str, name: str) -> SkillDraft | None:
        if role not in self._roles:
            return None
        snapshot = self._snapshot()
        async with snapshot.lock:
            version = snapshot.versions.get((role, name))
            if version is None:
                return None
            if version not in snapshot.packages:
                snapshot.packages[version] = await load_package(self._database, version)
            return snapshot.packages[version]

    async def _materialize(self, snapshot: SkillSnapshot, missing: set[str]) -> None:
        # Empty lists pin roles with no skills, including across handoff and resume.
        result: dict[str, list[SkillMetadata]] = {role: [] for role in missing}
        versions = {}
        for skill in await catalog(self._database, roles=missing):
            roles = missing.intersection(skill.roles)
            if not roles:
                continue
            version = skill.version
            digest = version.digest
            cache = f"{self.root}/_platform/{digest}"
            path = f"{cache}/{skill.name}"
            ready_path = f"{cache}/.ready"
            draft = await materialize_package(
                self._sandbox, path, ready_path, digest,
                partial(load_package, self._database, version.id),
            )
            if draft is not None:
                snapshot.packages[version.id] = draft
            metadata = SkillMetadata(
                name=skill.name,
                description=version.description,
                path=f"{path}/SKILL.md",
                license=None,
                compatibility=None,
                metadata={},
                allowed_tools=[],
            )
            for role in roles:
                result[role].append(metadata)
                versions[role, skill.name] = version.id
        snapshot.catalog.update(result)
        snapshot.versions.update(versions)


class RoleSkillsMiddleware(SkillsMiddleware):
    """Refresh the role catalog even when a previous turn checkpointed its metadata."""

    def __init__(
        self, backend: BackendProtocol, skills: TurnSkills, role: str | None, *, prepare=False
    ) -> None:
        super().__init__(backend=backend, sources=[skills.root], system_prompt=_SKILL_PROMPT)
        self._turn_skills = skills
        self._role = role
        self._prepare = prepare

    def _format_skills_locations(self) -> str:
        return ""

    def _format_skills_list(self, skills: list[SkillMetadata]) -> str:
        return super()._format_skills_list(skills) if skills else "当前没有可用技能。"

    async def abefore_agent(self, state, runtime, config) -> SkillsStateUpdate:
        if self._prepare:
            await self._turn_skills.prepare()
        managed = self._turn_skills.cached_for_role(self._role) if self._role is not None else []
        return SkillsStateUpdate(skills_metadata=managed, skills_load_errors=[])

    async def awrap_model_call(self, request, handler):
        if self._role is None:
            return await handler(request)
        return await super().awrap_model_call(request, handler)
