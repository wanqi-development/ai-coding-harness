"""Batch synchronization of Skill packages in a session sandbox."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from time import perf_counter
from uuid import uuid4

from ai_coding_harness.constants.paths import draft_root
from ai_coding_harness.core.skill_spec import SkillPackage
from ai_coding_harness.db.dao.skills import load_packages
from ai_coding_harness.sandbox.skill_packages import (
    clear_published_draft,
    stale_packages,
    write_package,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SkillManifest:
    version_id: int
    directory: str
    ready_path: str
    ready_value: str
    paths: tuple[str, ...]

    @classmethod
    def published(
        cls, root: str, *, version_id: int, name: str, digest: str, paths: Sequence[str],
    ) -> SkillManifest:
        cache = f"{root.rstrip('/')}/_platform/{digest}"
        return cls(version_id, f"{cache}/{name}", f"{cache}/.ready", digest, tuple(paths))

    @classmethod
    def draft(
        cls, session_id: str, *, version_id: int, name: str, revision: int,
        digest: str, paths: Sequence[str],
    ) -> SkillManifest:
        root = draft_root(session_id)
        return cls(
            version_id, f"{root}/{name}", f"{root}/.{name}.ready",
            f"{version_id}:{revision}:{digest}", tuple(paths),
        )


@dataclass(slots=True)
class SkillSyncResult:
    cached: set[SkillManifest]
    installed: set[SkillManifest]
    packages: dict[int, SkillPackage]


class SkillSynchronizer:
    def __init__(self, database, sandbox, root: str) -> None:
        self._database = database
        self._sandbox = sandbox
        self._root = root.rstrip("/")

    async def sync(
        self, manifests: Sequence[SkillManifest], *,
        packages: Mapping[int, SkillPackage] | None = None,
        published_drafts: Sequence[SkillManifest] = (),
    ) -> SkillSyncResult:
        started_at = perf_counter()
        targets = {}
        for item in manifests:
            key = (item.directory, item.ready_path, item.ready_value)
            targets.setdefault(key, item)
        entries = list(targets.values())
        manifest_path = f"{self._root}/_platform/.sync-{uuid4().hex}.json"
        stale, cleanup = await stale_packages(
            self._sandbox, manifest_path,
            [
                (index, item.directory, item.ready_path, item.ready_value, list(item.paths))
                for index, item in enumerate(entries)
            ],
            [(index, item.ready_path, item.ready_value) for index, item in enumerate(published_drafts)],
        )
        installed = [entries[index] for index in stale]
        needed = {item.version_id for item in installed}
        available = packages or {}
        loaded = {version_id: available[version_id] for version_id in needed if version_id in available}
        missing = needed - loaded.keys()
        if missing:
            loaded.update(await load_packages(self._database, missing))
        for index, reason in stale.items():
            item = entries[index]
            if reason == "missing_files":
                # Invalidate a matching marker before rewriting any of its files.
                await self._sandbox.write_file(item.ready_path, "")
            await write_package(self._sandbox, item.directory, loaded[item.version_id])
            await self._sandbox.write_file(item.ready_path, item.ready_value)
        for index in cleanup:
            item = published_drafts[index]
            await clear_published_draft(self._sandbox, item.directory, item.ready_path, item.ready_value)
        result = SkillSyncResult(set(entries) - set(installed), set(installed), loaded)
        if entries or cleanup:
            logger.info(
                "Skill 同步完成 total=%d cached=%d installed=%d drafts_cleaned=%d elapsed_ms=%.0f",
                len(entries), len(result.cached), len(result.installed), len(cleanup),
                (perf_counter() - started_at) * 1000,
            )
        return result
