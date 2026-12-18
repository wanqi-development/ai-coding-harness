"""PostgreSQL business database transaction and session lifecycle."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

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
        # Long-lived advisory locks must not occupy the pool serving agent queries.
        self._lease_engine = make_engine(settings, poolclass=NullPool)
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

    async def dispose(self) -> None:
        await self._engine.dispose()
        await self._lease_engine.dispose()

    @asynccontextmanager
    async def execution_lease(self):
        async with self._lease_engine.begin() as connection:
            yield connection
