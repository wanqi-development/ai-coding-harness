"""Boot LangGraph against a fresh PostgreSQL schema shared by two workers."""

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.store.postgres.aio import AsyncPostgresStore

from ai_coding_harness.session import state
from tests.postgres_database import postgres_dsn


async def test_concurrent_first_boot_and_transactional_runtime():
    settings = SimpleNamespace(postgres_url=postgres_dsn())
    async with AsyncExitStack() as stack:
        async def start():
            store = await state.build_store(settings)
            stack.push_async_callback(state.close_persistence, store)
            saver = await state.build_checkpointer(settings)
            stack.push_async_callback(state.close_persistence, saver)
            return store, saver

        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(start())
            second = tasks.create_task(start())
        left, writer = first.result()
        right, reader = second.result()
        for resource in (left, writer, right, reader):
            async with resource.conn.connection() as conn:
                assert not conn.autocommit

        await left.aput(("memory",), "index", {"content": "shared"})
        assert (await right.aget(("memory",), "index")).value == {"content": "shared"}
        config = {"configurable": {"thread_id": "repository-memory:1", "checkpoint_ns": ""}}
        snapshot = empty_checkpoint()
        saved = await writer.aput(config, snapshot, {"source": "update", "step": 1}, {})
        assert (await reader.aget_tuple(saved)).checkpoint["id"] == snapshot["id"]
    assert all(obj.conn.closed for obj in (left, writer, right, reader))


async def test_failed_boot_releases_migration_connection_before_pool_creation(monkeypatch):
    settings = SimpleNamespace(postgres_url=postgres_dsn())
    connections = []

    async def fail(store):
        connections.append(store.conn)
        assert store.conn.autocommit
        raise RuntimeError("setup failed")

    open_pool = AsyncMock()
    with monkeypatch.context() as patch:
        patch.setattr(AsyncPostgresStore, "setup", fail)
        patch.setattr(state, "_open_pool", open_pool)
        with pytest.raises(RuntimeError, match="setup failed"):
            await state.build_store(settings)
    open_pool.assert_not_called()
    assert connections[0].closed
    store = await state.build_store(settings)
    await state.close_persistence(store)
