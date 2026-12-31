"""PostgreSQL LangGraph persistence."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.store.base import BaseStore

from ai_coding_harness.config import Settings

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

_POOL_MAX_IDLE = 300.0


async def _setup_schema(factory, conninfo: str) -> None:
    # LangGraph migrations include CREATE INDEX CONCURRENTLY. Its single-connection
    # factory enables autocommit. Close that connection to release the session lock
    # even on cancellation, before opening the transactional runtime pool.
    async with factory.from_conn_string(conninfo) as bootstrap:
        # A blocking lock request keeps a transaction snapshot alive, which
        # CREATE INDEX CONCURRENTLY in the lock holder can itself wait for.
        while True:
            cursor = await bootstrap.conn.execute(
                "SELECT pg_try_advisory_lock(hashtextextended('ai_coding_harness.langgraph.setup', 0)) AS acquired"
            )
            if (await cursor.fetchone())["acquired"]:
                break
            await asyncio.sleep(0.1)
        await bootstrap.setup()


async def _open_pool(conninfo: str) -> AsyncConnectionPool:
    """打开一个 psycopg 异步连接池。

    表已由 setup() 建好，常规读写走事务（``autocommit=False``）。
    ``prepare_threshold=0`` 避免连接池下 prepared statement 复用的坑。

    ``check`` 在每次取用前验活（打一个真实往返）：没有它时，隧道断连后的死连接会被
    原样交给调用方，首个查询即抛 ``OperationalError``，把整轮运行打断。
    """
    from psycopg_pool import AsyncConnectionPool

    pool = AsyncConnectionPool(
        conninfo=conninfo,
        open=False,
        max_idle=_POOL_MAX_IDLE,
        check=AsyncConnectionPool.check_connection,
        kwargs={"autocommit": False, "prepare_threshold": 0},
    )
    await pool.open()
    return pool


async def build_checkpointer(settings: Settings) -> BaseCheckpointSaver:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    await _setup_schema(AsyncPostgresSaver, settings.postgres_url)
    pool = await _open_pool(settings.postgres_url)
    saver = AsyncPostgresSaver(pool)
    saver._harness_closeable = pool  # type: ignore[attr-defined]
    return saver


async def build_store(settings: Settings) -> BaseStore:
    from langgraph.store.postgres.aio import AsyncPostgresStore

    await _setup_schema(AsyncPostgresStore, settings.postgres_url)
    pool = await _open_pool(settings.postgres_url)
    store = AsyncPostgresStore(pool)
    store._harness_closeable = pool  # type: ignore[attr-defined]
    return store


async def close_persistence(*objects: BaseCheckpointSaver | BaseStore) -> None:
    """Close PostgreSQL pools tied to persistence objects."""
    seen: set[int] = set()
    for item in objects:
        closeable = getattr(item, "_harness_closeable", None)
        if closeable is None or id(closeable) in seen:
            continue
        seen.add(id(closeable))
        closer = getattr(closeable, "close", None)
        if closer is None:
            continue
        result = closer()
        if hasattr(result, "__await__"):
            await result
