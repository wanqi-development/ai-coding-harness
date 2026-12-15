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
            row = await dao.get_session_by_public_id(db, public_id=parsed)
        if row is None:
            return None
        if row.status != "active":
            return None
        session = Session.from_row(row)
    if session.status != "active":
        return None
    await refresh_session_context(session, database, settings)
    if not session.repositories:
        return None
    if cached is None and cache is not None:
        await cache.put_if_absent(SessionSnapshot.from_session(session))
    return session


__all__ = ["load_worker_session"]
