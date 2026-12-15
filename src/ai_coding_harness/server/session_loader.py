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
    try:
        parsed = uuid.UUID(public_id)
    except ValueError:
        return None
    # A queued job can outlive archive cache invalidation on another worker.
    async with database.session() as db:
        row = await dao.get_session_by_public_id(db, public_id=parsed)
    if row is None or row.status != "active":
        return None
    cached = await cache.get(public_id) if cache is not None else None
    session = cached.to_session() if cached else Session.from_row(row)
    if session.db_id != row.id or session.user_id != row.user_id or session.status != "active":
        return None
    await refresh_session_context(session, database, settings)
    if not session.repositories:
        return None
    if cached is None and cache is not None:
        await cache.put_if_absent(SessionSnapshot.from_session(session))
    return session


__all__ = ["load_worker_session"]
