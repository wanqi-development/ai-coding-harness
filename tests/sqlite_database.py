"""In-process SQLite database fixture for storage-agnostic DAO tests."""

from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ai_coding_harness.db import Base, Database


class SQLiteTestDatabase(Database):
    def __init__(self, settings):
        self._engine = create_async_engine(settings.resolved_database_url)
        # Emulate advisory lock availability for single-process HTTP fixture tests.
        # Production locking still goes through PostgreSQL; this does not test contention.
        @event.listens_for(self._engine.sync_engine, "connect")
        def register_advisory_lock(connection, _):
            connection.run_async(_register_advisory_lock_functions)

        self._session_factory = async_sessionmaker(self._engine, expire_on_commit=False)

    async def prepare(self):
        async with self._engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)


async def _register_advisory_lock_functions(connection):
    await connection.create_function("hashtext", 1, lambda _key: 1)
    await connection.create_function("pg_advisory_xact_lock", 1, lambda _key: 1)
    await connection.create_function("hashtextextended", 2, lambda _key, _seed: 1)
    await connection.create_function("pg_try_advisory_xact_lock", 1, lambda _key: 1)
