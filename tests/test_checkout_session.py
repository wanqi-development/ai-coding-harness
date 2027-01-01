"""PostgreSQL checkout locks must work across independent worker pools."""

import asyncio

import pytest
from sqlalchemy import text

from ai_coding_harness.config import Settings
from tests.postgres_database import PostgresTestDatabase, postgres_url


async def test_checkout_session_serializes_one_pair_and_releases_after_cancellation():
    settings = Settings(_env_file=None, database_url=postgres_url())
    worker = PostgresTestDatabase(settings)
    other = PostgresTestDatabase(settings)
    acquired = asyncio.Event()
    waiting = asyncio.Event()

    async def owner():
        async with worker.checkout_session(4, 12) as db:
            async with db.begin():
                await db.execute(text("SELECT 1"))
            assert not db.in_transaction()
            acquired.set()
            await asyncio.Event().wait()

    async def contender():
        waiting.set()
        async with other.checkout_session(4, 12):
            return "resumed"

    async def exercise():
        task = asyncio.create_task(owner())
        try:
            await asyncio.wait_for(acquired.wait(), 5)
            pending = asyncio.create_task(contender())
            await waiting.wait()
            async with other.checkout_session(4, 13), other.checkout_session(5, 12):
                assert not pending.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await pending == "resumed"
            # A leaked session-level lock can be reacquired recursively by the same
            # pool connection. Probe from the other worker after an exception.
            with pytest.raises(ValueError):
                async with other.checkout_session(4, 12) as db, db.begin():
                    raise ValueError("rollback")
            async with worker.checkout_session(4, 12):
                pass
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        await asyncio.wait_for(exercise(), 15)
    finally:
        await worker.dispose()
        await other.dispose()
