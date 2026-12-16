"""Sync current published Skills and a session owner's saved drafts."""

from ai_coding_harness.agent.skill_snapshot import SkillSnapshot
from ai_coding_harness.constants.paths import SANDBOX_SKILLS_DIR, draft_root
from ai_coding_harness.db.dao import skills
from ai_coding_harness.sandbox.skill_sync import SkillManifest, SkillSynchronizer


def draft_ready_path(session_id: str, name: str) -> str:
    return f"{draft_root(session_id)}/.{name}.ready"


def draft_ready_value(version) -> str:
    return f"{version.id}:{version.revision}:{version.digest}"


def published_location(root: str, name: str, digest: str) -> tuple[str, str]:
    cache = f"{root.rstrip('/')}/_platform/{digest}"
    return f"{cache}/{name}", f"{cache}/.ready"


async def sync_skill_workspace(
    database, sandbox, session, actor_id: int | None, *,
    published_root: str | None = None, include_drafts: bool = True,
) -> SkillSnapshot:
    """Prepare published Skills and optionally this session owner's saved drafts."""
    manifests = []
    cleanup = []
    snapshot = SkillSnapshot()
    can_edit = include_drafts and actor_id is not None and actor_id == session.user_id
    if published_root is not None:
        for publication in await skills.published_manifests(database):
            version = publication.version
            manifest = SkillManifest.published(
                published_root, version_id=version.id, name=version.name,
                digest=version.digest, paths=publication.paths,
            )
            manifests.append(manifest)
            snapshot.published_versions.add(version.id)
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
            if (
                can_edit and version.session_id == session.db_id
                and version.user_id == actor_id and version.revision is not None
            ):
                cleanup.append(SkillManifest.draft(
                    session.public_id, version_id=version.id, name=version.name,
                    revision=version.revision, digest=version.digest, paths=(),
                ))
    if can_edit:
        for version, paths in await skills.sync_manifests(
            database, draft_owner=(session.db_id, actor_id),
        ):
            manifests.append(SkillManifest.draft(
                session.public_id, version_id=version.id, name=version.name,
                revision=version.revision, digest=version.digest, paths=paths,
            ))

    result = await SkillSynchronizer(database, sandbox, published_root or SANDBOX_SKILLS_DIR).sync(
        manifests, published_drafts=cleanup,
    )
    snapshot.packages.update(result.packages)
    return snapshot


async def restore_session_drafts(database, sandbox, session, actor_id: int | None) -> None:
    await sync_skill_workspace(database, sandbox, session, actor_id)


class MissingResumeSkills(ValueError):
    """An exact published package required by a paused turn is unavailable."""


async def restore_published_skills(database, sandbox, root: str, snapshot: SkillSnapshot) -> None:
    expected = snapshot.published_versions | set(snapshot.versions.values())
    if not expected:
        return
    publications = await skills.published_manifests(database, version_ids=expected)
    missing = expected - {item.version.id for item in publications}
    if missing:
        ids = "、".join(str(version_id) for version_id in sorted(missing))
        raise MissingResumeSkills(f"本轮依赖的 Skill 原版本已不可用（版本 ID {ids}）。本轮已结束，请重新发起请求。")
    manifests = [
        SkillManifest.published(
            root, version_id=item.version.id, name=item.version.name,
            digest=item.version.digest, paths=item.paths,
        )
        for item in publications
    ]
    result = await SkillSynchronizer(database, sandbox, root).sync(manifests, packages=snapshot.packages)
    snapshot.packages.update(result.packages)
