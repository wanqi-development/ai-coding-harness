"""PostgreSQL business database transaction and session lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ai_coding_harness.config import Settings


def make_engine(settings: Settings, **options):
    return create_async_engine(
        settings.resolved_database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": max(1, settings.postgres_connect_timeout_seconds)},
        **options,
    )


class Database:
    """One async engine shared by the application's DAOs."""

    def __init__(self, settings: Settings) -> None:
        self._engine = make_engine(settings)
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
        key = func.hashtextextended(f"task-checkout:{task_id}:{session_repo_id}", 0)
        while True:
            async with self._engine.connect() as conn:
                try:
                    async with conn.begin():
                        acquired = await conn.scalar(select(func.pg_try_advisory_lock(key)))
                except BaseException:
                    # A cancelled acquisition may have succeeded on the server.
                    await conn.invalidate()
                    raise
                if acquired:
                    try:
                        async with AsyncSession(conn, expire_on_commit=False, autobegin=False) as db:
                            yield db
                    finally:
                        if not conn.invalidated:
                            try:
                                async with conn.begin():
                                    if not await conn.scalar(select(func.pg_advisory_unlock(key))):
                                        raise RuntimeError("任务仓库准备锁已失效")
                            except BaseException:
                                await conn.invalidate()
                                raise
                    return
            await asyncio.sleep(0.1)

    async def dispose(self) -> None:
        await self._engine.dispose()
