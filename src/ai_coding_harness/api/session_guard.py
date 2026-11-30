"""Serialize session mutations that can race with archiving."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


@asynccontextmanager
async def session_mutation(
    request: Request, session_id: str
) -> AsyncIterator[AsyncSession | None]:
    try:
        key = str(uuid.UUID(session_id))
    except ValueError:
        key = session_id
    state = request.app.state
    settings = getattr(state, "settings", None)
    if settings is not None and not settings.is_standalone:
        async with state.database.session() as db:
            if not await db.scalar(
                select(func.pg_try_advisory_xact_lock(func.hashtextextended(f"session:{key}", 0)))
            ):
                raise HTTPException(status_code=409, detail="会话正在处理其他操作，请稍后重试")
            yield db
        return

    # Standalone runs in a single process. The set is accessed on its event loop.
    busy = getattr(state, "session_mutations", None)
    if busy is None:
        busy = state.session_mutations = set()
    if key in busy:
        raise HTTPException(status_code=409, detail="会话正在处理其他操作，请稍后重试")
    busy.add(key)
    try:
        yield None
    finally:
        busy.remove(key)


async def guard_session_mutation(request: Request, session_id: str):
    async with session_mutation(request, session_id):
        yield
