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
        yield db


async def guard_session_mutation(request: Request, session_id: str):
    async with session_mutation(request, session_id):
        yield
