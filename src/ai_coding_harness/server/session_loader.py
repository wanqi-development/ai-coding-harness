"""Resolve a durable Session for an Agent worker job."""

from __future__ import annotations

import uuid

from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.session.context import Session, refresh_session_context
from ai_coding_harness.session.session_cache import SessionSnapshot, SessionSnapshotCache


async def load_worker_session(
    *,
    settings: Settings,
    database: Database,
    cache: SessionSnapshotCache | None,
    public_id: str,
) -> Session | None:
    cached = await cache.get(public_id) if cache is not None else None
    if cached is not None:
        session = cached.to_session()
    else:
        try:
            parsed = uuid.UUID(public_id)
        except ValueError:
            return None
        async with database.session() as db:
            found = await dao.get_session_with_repo(db, public_id=parsed)
        if found is None:
            return None
        row, repo = found
        if repo is None or row.status != "active":
            return None
        session = Session.from_rows(row, repo)
        if cache is not None:
            await cache.put_if_absent(SessionSnapshot.from_session(session))
    if session.status != "active":
        return None
    await refresh_session_context(session, database, settings)
    return session


__all__ = ["load_worker_session"]
