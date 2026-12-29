"""PostgreSQL business database transaction and session lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import PurePosixPath

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ai_coding_harness.config import Settings


def make_engine(settings: Settings, **options):
    return create_async_engine(
        settings.resolved_database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": max(1, settings.postgres_connect_timeout_seconds)},
        **options,
    )


class Database:
    """Business sessions and worktree locks with independent connection pools."""

    def __init__(self, settings: Settings) -> None:
        self._engine = make_engine(settings)
        # A locked tool can still borrow a business connection for approval or Git receipts.
        self._execution_engine = make_engine(settings)
        self._session_factory = async_sessionmaker(self._engine, expire_on_commit=False)

    async def prepare(self) -> None:
        """PostgreSQL schema is managed by Alembic."""

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self._session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    @asynccontextmanager
    async def checkout_session(self, task_id: int, session_repo_id: int) -> AsyncIterator[AsyncSession]:
        """Keep one PostgreSQL session lock across short, explicit checkout transactions.

        Waiting workers return the connection to the pool between attempts.
        The owner uses the same connection for all reads and writes, including
        cleanup, so an exhausted pool cannot prevent it from releasing the lock.
        """
        async with (
            _advisory_lock(self._engine, f"task-checkout:{task_id}:{session_repo_id}") as conn,
            AsyncSession(conn, expire_on_commit=False, autobegin=False) as db,
        ):
            yield db

    @asynccontextmanager
    async def workspace_execution(self, directory: str, *, shared: bool) -> AsyncIterator[None]:
        """Use the physical task path across QA, coding and recovery workers."""
        key = f"workspace-execution:{PurePosixPath(directory)}"
        async with _advisory_lock(self._execution_engine, key, shared=shared):
            yield

    async def dispose(self) -> None:
        await self._execution_engine.dispose()
        await self._engine.dispose()


@asynccontextmanager
async def _advisory_lock(engine: AsyncEngine, identity: str, *, shared: bool = False) -> AsyncIterator[AsyncConnection]:
    key = func.hashtextextended(identity, 0)
    acquire = func.pg_try_advisory_lock_shared if shared else func.pg_try_advisory_lock
    release = func.pg_advisory_unlock_shared if shared else func.pg_advisory_unlock
    while True:
        async with engine.connect() as conn:
            try:
                async with conn.begin():
                    acquired = await conn.scalar(select(acquire(key)))
            except BaseException:
                # A cancelled acquisition may have succeeded on the server.
                await conn.invalidate()
                raise
            if acquired:
                try:
                    yield conn
                finally:
                    if not conn.invalidated:
                        try:
                            async with conn.begin():
                                if not await conn.scalar(select(release(key))):
                                    raise RuntimeError("仓库锁已失效")
                        except BaseException:
                            await conn.invalidate()
                            raise
                return
        await asyncio.sleep(0.1)
