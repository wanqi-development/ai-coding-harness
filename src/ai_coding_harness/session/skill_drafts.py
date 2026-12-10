"""Restore a session owner's persisted skill drafts into its workspace."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ai_coding_harness.constants.paths import draft_root
from ai_coding_harness.db import Database
from ai_coding_harness.db.dao import skill_drafts
from ai_coding_harness.sandbox.proxy import OpenSandboxProxy
from ai_coding_harness.sandbox.skill_packages import write_package

if TYPE_CHECKING:
    from ai_coding_harness.session.manager import Session


async def restore_session_drafts(
    database: Database, sandbox: OpenSandboxProxy, session: Session, actor_id: int | None
) -> None:
    if actor_id is None or actor_id != session.user_id:
        return
    root = draft_root(session.public_id)
    entries = await skill_drafts.list_unpublished_draft_revisions(database, session.db_id, actor_id)
    for name, revision in entries:
        marker = f"{root}/.{name}.revision"
        if await sandbox.read_optional_file(marker) == str(revision):
            continue
        current = await skill_drafts.load_draft(database, session.db_id, actor_id, name)
        if current is None:
            continue
        row, bundle = current
        if row.revision == row.published_revision:
            continue
        await write_package(sandbox, f"{root}/{row.name}", bundle)
        await sandbox.write_file(marker, str(row.revision))
