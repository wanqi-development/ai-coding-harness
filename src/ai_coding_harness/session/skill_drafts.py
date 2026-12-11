"""Sync current published Skills and a session owner's saved drafts."""

from uuid import uuid4

from ai_coding_harness.constants.paths import SANDBOX_SKILLS_DIR, draft_root
from ai_coding_harness.db.dao import skills
from ai_coding_harness.sandbox.skill_packages import (
    clear_published_draft,
    stale_packages,
    write_package,
)


def draft_ready_path(session_id: str, name: str) -> str:
    return f"{draft_root(session_id)}/.{name}.ready"


def draft_ready_value(version) -> str:
    return f"{version.id}:{version.revision}:{version.digest}"


def published_location(root: str, name: str, digest: str) -> tuple[str, str]:
    cache = f"{root.rstrip('/')}/_platform/{digest}"
    return f"{cache}/{name}", f"{cache}/.ready"


async def sync_skill_workspace(
    database, sandbox, session, actor_id: int | None, *, published_root: str | None = None,
) -> None:
    """Check both namespaces in one shell call, and load only stale packages."""
    entries = []
    cleanup = {}
    can_edit = actor_id is not None and actor_id == session.user_id
    drafts_root = draft_root(session.public_id)
    if published_root is not None:
        for version, paths in await skills.sync_manifests(database):
            directory, marker = published_location(published_root, version.name, version.digest)
            entries.append((version.id, directory, marker, version.digest, paths))
            if (
                can_edit and version.session_id == session.db_id
                and version.user_id == actor_id and version.revision is not None
            ):
                cleanup[version.id] = (
                    f"{drafts_root}/{version.name}",
                    draft_ready_path(session.public_id, version.name), draft_ready_value(version),
                )
    if can_edit:
        for version, paths in await skills.sync_manifests(
            database, draft_owner=(session.db_id, actor_id),
        ):
            entries.append((
                version.id, f"{drafts_root}/{version.name}",
                draft_ready_path(session.public_id, version.name), draft_ready_value(version), paths,
            ))

    manifest_root = (published_root or SANDBOX_SKILLS_DIR).rstrip("/")
    manifest_path = f"{manifest_root}/_platform/.sync-{uuid4().hex}.json"
    stale, pending_cleanup = await stale_packages(
        sandbox, manifest_path, entries,
        [(version_id, marker, expected) for version_id, (_, marker, expected) in cleanup.items()],
    )
    for version_id, directory, marker, expected, _ in entries:
        if version_id not in stale:
            continue
        package = await skills.load_package(database, version_id)
        await write_package(sandbox, directory, package)
        await sandbox.write_file(marker, expected)
    for version_id in pending_cleanup:
        await clear_published_draft(sandbox, *cleanup[version_id])


async def restore_session_drafts(database, sandbox, session, actor_id: int | None) -> None:
    await sync_skill_workspace(database, sandbox, session, actor_id)
