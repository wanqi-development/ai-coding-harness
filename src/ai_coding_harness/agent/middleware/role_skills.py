"""Materialize the active platform catalog and expose each role's assigned skills."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Any

from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.skills import (
    SkillMetadata,
    SkillsMiddleware,
    SkillsStateUpdate,
)

from ai_coding_harness.core.skill_spec import SkillDraft
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.skills import catalog, load_package
from ai_coding_harness.sandbox.skill_packages import materialize_package
from ai_coding_harness.tools.context import get_configurable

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
        self._lock = asyncio.Lock()
        self._catalog: dict[str, list[SkillMetadata]] | None = None
        self._versions: dict[tuple[str, str], int] = {}
        self._packages: dict[int, SkillDraft] = {}

    async def prepare(self) -> None:
        async with self._lock:
            self._restore_snapshot()
            if self._catalog is not None:
                return
            self._catalog = await self._materialize()
            state = get_configurable("turn_state")
            if state is not None:
                state.skill_snapshot = {
                    "catalog": self._catalog,
                    "versions": [
                        [role, name, version]
                        for (role, name), version in self._versions.items()
                    ],
                }

    def _restore_snapshot(self) -> None:
        state = get_configurable("turn_state")
        snapshot = getattr(state, "skill_snapshot", None)
        if self._catalog is None and snapshot is not None:
            self._catalog = snapshot["catalog"]
            self._versions = {(role, name): vid for role, name, vid in snapshot["versions"]}

    async def for_role(self, role: str) -> list[SkillMetadata]:
        await self.prepare()
        return self.cached_for_role(role)

    def cached_for_role(self, role: str) -> list[SkillMetadata]:
        self._restore_snapshot()
        return (self._catalog or {}).get(role, [])

    async def package_for_role(self, role: str, name: str) -> SkillDraft | None:
        self._restore_snapshot()
        version = self._versions.get((role, name))
        if version is None:
            return None
        async with self._lock:
            if version not in self._packages:
                self._packages[version] = await load_package(self._database, version)
            return self._packages[version]

    async def _materialize(self) -> dict[str, list[SkillMetadata]]:
        result: dict[str, list[SkillMetadata]] = {}
        for skill in await catalog(self._database, roles=self._roles):
            roles = self._roles.intersection(skill.roles)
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
                self._packages[version.id] = draft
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
                result.setdefault(role, []).append(metadata)
                self._versions[role, skill.name] = version.id
        return result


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
