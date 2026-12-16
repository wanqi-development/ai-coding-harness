"""Role assignments pinned for one turn. Only metadata and version IDs survive a pause."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from deepagents.middleware.skills import SkillMetadata

from ai_coding_harness.core.skill_spec import SkillPackage


@dataclass(slots=True)
class SkillSnapshot:
    catalog: dict[str, list[SkillMetadata]] = field(default_factory=dict)
    versions: dict[tuple[str, str], int] = field(default_factory=dict)
    published_versions: set[int] = field(default_factory=set)
    packages: dict[int, SkillPackage] = field(default_factory=dict)
    # 只在当前运行时去重。恢复时沙箱可能已重建，需要重新核验。
    initialized: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def checkpoint(self) -> dict[str, Any] | None:
        if not (self.catalog or self.versions or self.published_versions):
            return None
        return {
            "published_versions": sorted(self.published_versions),
            "catalog": dict(self.catalog),
            "versions": [[role, name, version] for (role, name), version in self.versions.items()],
        }

    @classmethod
    def restore(cls, snapshot: dict[str, Any] | None) -> SkillSnapshot:
        if not snapshot:
            return cls()
        return cls(
            published_versions=set(snapshot.get("published_versions", ())),
            catalog=dict(snapshot["catalog"]),
            versions={(role, name): version for role, name, version in snapshot["versions"]},
        )
