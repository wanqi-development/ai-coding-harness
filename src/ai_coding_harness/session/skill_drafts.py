"""Sync current or pinned published Skills and a session owner's saved drafts."""

import logging

from langgraph.errors import GraphBubbleUp

from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.constants.paths import SANDBOX_SKILLS_DIR, draft_root
from ai_coding_harness.db.dao import skills
from ai_coding_harness.sandbox.skill_sync import SkillManifest, SkillSynchronizer, SkillSyncResult

logger = logging.getLogger(__name__)


def draft_ready_path(session_id: str, name: str) -> str:
    return f"{draft_root(session_id)}/.{name}.ready"


def draft_ready_value(version) -> str:
    return f"{version.id}:{version.revision}:{version.digest}"


async def _publications(database, session, pinned: SkillSnapshot | None) -> list[skills.PublishedManifest]:
    if pinned is None:
        return await skills.published_manifests(database)
    expected = pinned.published_versions | set(pinned.versions.values())
    if not expected:
        return []
    publications = await skills.published_manifests(database, version_ids=expected)
    missing = expected - {item.version.id for item in publications}
    if missing:
        logger.warning("跳过不可用的 Skill 原版本 session_id=%s version_ids=%s", session.db_id, sorted(missing))
    return publications


def _role_snapshot(
    publications: list[tuple[skills.PublishedManifest, SkillManifest]],
    pinned: SkillSnapshot | None,
    result: SkillSyncResult,
) -> SkillSnapshot:
    """只向角色暴露已核验成功的正式版本。恢复时沿用原角色分配。"""
    ready = {item.version_id for item in result.cached | result.installed}
    snapshot = SkillSnapshot()
    for publication, manifest in publications:
        if manifest.version_id not in ready:
            continue
        snapshot.published_versions.add(manifest.version_id)
        if manifest.version_id in result.packages:
            snapshot.packages[manifest.version_id] = result.packages[manifest.version_id]
        if pinned is not None:
            continue
        version = publication.version
        for role in publication.roles:
            snapshot.catalog.setdefault(role, []).append({
                "name": version.name,
                "description": version.description,
                "path": f"{manifest.directory}/SKILL.md",
                "license": None,
                "compatibility": None,
                "metadata": {},
                "allowed_tools": [],
            })
            snapshot.versions[role, version.name] = version.id
    if pinned is not None:
        snapshot.versions = {
            key: version for key, version in pinned.versions.items() if version in snapshot.published_versions
        }
        snapshot.catalog = {
            role: [item for item in items if (role, item["name"]) in snapshot.versions]
            for role, items in pinned.catalog.items()
        }
    return snapshot


async def sync_skill_workspace(
    database, sandbox, session, actor_id: int | None, *,
    published_root: str | None = None, include_drafts: bool = True,
    pinned: SkillSnapshot | None = None,
) -> SkillSnapshot:
    """中断恢复只取原版本和原角色分配，草稿始终按当前会话及操作者核验。"""
    manifests = []
    cleanup = []
    publications = []
    can_edit = include_drafts and actor_id is not None and actor_id == session.user_id
    if published_root is not None:
        # 拿到platform_version, paths. roles
        for publication in await _publications(database, session, pinned):
            version = publication.version
            manifest = SkillManifest.published(
                published_root, version_id=version.id, name=version.name,
                digest=version.digest, paths=publication.paths,
            )
            manifests.append(manifest)
            publications.append((publication, manifest))
            if (
                can_edit and version.session_id == session.db_id
                and version.user_id == actor_id and version.revision is not None
            ):
                cleanup.append(SkillManifest.draft(
                    session.public_id, version_id=version.id, name=version.name,
                    revision=version.revision, digest=version.digest, paths=(),
                ))
    if can_edit:
        try:
            drafts = await skills.draft_manifests(database, session_id=session.db_id, user_id=actor_id)
        except GraphBubbleUp:
            raise
        except Exception:
            logger.exception("查询 Skill 草稿失败，继续同步已发布版本 session_id=%s", session.db_id)
            drafts = []
        for version, paths in drafts:
            manifests.append(SkillManifest.draft(
                session.public_id, version_id=version.id, name=version.name,
                revision=version.revision, digest=version.digest, paths=paths,
            ))

    result = await SkillSynchronizer(database, sandbox, published_root or SANDBOX_SKILLS_DIR).sync(
        manifests, published_drafts=cleanup, best_effort=True,
    )
    return _role_snapshot(publications, pinned, result)
