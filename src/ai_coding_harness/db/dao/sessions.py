"""会话与仓库绑定相关的 DAO。"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import AgentSession, RepositoryIdentity, SessionRepository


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


async def list_active_repositories_for_user(
    db: AsyncSession, *, user_id: int
) -> list[RepositoryIdentity]:
    """Verify a shared repository only once across the user's active sessions."""
    query = (
        select(RepositoryIdentity)
        .join(SessionRepository, SessionRepository.repository_id == RepositoryIdentity.id)
        .join(AgentSession, AgentSession.id == SessionRepository.session_id)
        .where(AgentSession.user_id == user_id, AgentSession.status == "active")
        .distinct()
        .order_by(RepositoryIdentity.id)
    )
    return list(await db.scalars(query))
