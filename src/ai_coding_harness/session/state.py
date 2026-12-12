"""PostgreSQL LangGraph persistence."""

from __future__ import annotations

from typing import TYPE_CHECKING

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.store.base import BaseStore

from ai_coding_harness.config import Settings

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

_POOL_MAX_IDLE = 300.0


async def _open_pool(conninfo: str) -> AsyncConnectionPool:
    """打开一个 psycopg 异步连接池。

    表已由 setup() 建好，常规读写走事务（``autocommit=False``）。
    ``prepare_threshold=0`` 避免连接池下 prepared statement 复用的坑。

    ``check`` 在每次取用前验活（打一个真实往返）：没有它时，隧道断连后的死连接会被
    原样交给调用方，首个查询即抛 ``OperationalError``，把整轮运行打断。

    注意：若将来 langgraph 升级新增含 ``CREATE INDEX CONCURRENTLY`` 的迁移，
    ``setup()`` 在非 autocommit 下会失败，届时需临时用 autocommit 连接跑迁移。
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

    pool = await _open_pool(settings.postgres_url)
    saver = AsyncPostgresSaver(pool)
    await saver.setup()
    saver._harness_closeable = pool  # type: ignore[attr-defined]
    return saver


async def build_store(settings: Settings) -> BaseStore:
    from langgraph.store.postgres.aio import AsyncPostgresStore

    pool = await _open_pool(settings.postgres_url)
    store = AsyncPostgresStore(pool)
    await store.setup()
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
