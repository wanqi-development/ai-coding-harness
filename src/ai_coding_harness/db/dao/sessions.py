"""会话与仓库绑定相关的 DAO。"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.dao.session_repositories import RepositoryBinding, bindings_by_session
from ai_coding_harness.db.models import AgentSession


# ---------------------------------------------------------------------------
# sessions
# ---------------------------------------------------------------------------
async def create_session(
    db: AsyncSession,
    *,
    public_id: uuid.UUID,
    user_id: int | None = None,
    title: str | None = None,
) -> AgentSession:
    row = AgentSession(
        public_id=public_id,
        workspace_id=uuid.uuid4(),
        user_id=user_id,
        title=title,
    )
    db.add(row)
    await db.flush()
    return row


async def get_session_by_public_id(db: AsyncSession, public_id: uuid.UUID) -> AgentSession | None:
    return await db.scalar(select(AgentSession).where(AgentSession.public_id == public_id))


async def get_session(db: AsyncSession, session_id: int) -> AgentSession | None:
    return await db.get(AgentSession, session_id)


async def list_sessions(db: AsyncSession, *, limit: int = 50) -> list[AgentSession]:
    rows = await db.scalars(
        select(AgentSession).order_by(AgentSession.created_at.desc()).limit(limit)
    )
    return list(rows)


async def list_sessions_for_user(
    db: AsyncSession, *, limit: int = 50, user_id: int | None = None,
) -> list[AgentSession]:
    query = (
        select(AgentSession)
        .where(AgentSession.status != "destroyed")
        .order_by(AgentSession.created_at.desc(), AgentSession.id.desc())
        .limit(limit)
    )
    if user_id is not None:
        query = query.where(AgentSession.user_id == user_id)
    return list(await db.scalars(query))


async def list_active_session_bindings_for_user(
    db: AsyncSession, *, user_id: int
) -> list[tuple[AgentSession, RepositoryBinding]]:
    """当前用户所有活跃业务会话及其仓库（凭据变更校验/缓存刷新用）。"""
    rows = await db.scalars(
        select(AgentSession).where(
            AgentSession.user_id == user_id, AgentSession.status == "active",
        ).order_by(AgentSession.id)
    )
    sessions = list(rows)
    grouped = await bindings_by_session(db, [row.id for row in sessions])
    return [(row, binding) for row in sessions for binding in grouped.get(row.id, ())]


async def bump_user_session_credentials(
    db: AsyncSession,
    *,
    user_id: int,
    session_ids: set[int],
) -> list[AgentSession]:
    """按实际绑定仓库的平台递增会话版本，不复制凭据到会话行。"""
    if not session_ids:
        return []
    rows = await db.scalars(
        select(AgentSession).where(
            AgentSession.user_id == user_id,
            AgentSession.status == "active",
            AgentSession.id.in_(session_ids),
        )
    )
    out = list(rows)
    for row in out:
        row.credential_version = int(row.credential_version or 0) + 1
        row.session_version = int(row.session_version or 0) + 1
    await db.flush()
    return out
