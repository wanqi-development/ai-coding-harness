"""Serialize session mutations that can race with archiving."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.api.session_lookup import current_user_id
from ai_coding_harness.db.models import AgentSession


@asynccontextmanager
async def session_mutation(
    request: Request, session_id: str, *, active_id: int | None = None,
) -> AsyncIterator[AsyncSession]:
    try:
        key = str(uuid.UUID(session_id))
    except ValueError:
        key = session_id
    state = request.app.state
    async with state.database.session() as db:
        if not await db.scalar(
            select(func.pg_try_advisory_xact_lock(func.hashtextextended(f"session:{key}", 0)))
        ):
            raise HTTPException(status_code=409, detail="会话正在处理其他操作，请稍后重试")
        # Resolution can involve cache and repository I/O. Recheck after taking
        # the lock in case an archive or deletion won the race.
        if active_id is not None:
            row = await db.get(AgentSession, active_id)
            actor = current_user_id(request)
            if (row is None or str(row.public_id) != key or row.status != "active"
                    or (actor is not None and row.user_id != actor)):
                raise HTTPException(409, "会话已变更，请刷新后重试。")
        yield db
