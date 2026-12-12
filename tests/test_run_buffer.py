"""Inline replay bounds and distributed session lock behavior."""

from __future__ import annotations

import asyncio

import pytest

from ai_coding_harness.server.run_store import (
    RedisRunLock,
    RunCursorExpired,
    run_buffer_key,
)
from tests.fake_redis import FakeRedis
from tests.memory_run_store import MemoryRunBuffer


async def test_inline_frame_numbers_keep_counting_after_trimming():
    buffer = MemoryRunBuffer(max_frames=3)
    key = run_buffer_key("session", await buffer.open("session"))
    for i in range(5):
        assert await buffer.append(key, {"type": "ai", "content": str(i)}) == i + 1
    with pytest.raises(RunCursorExpired):
        await buffer.read(key, 0)
    assert await buffer.read(key, 2) == [
        (3, {"type": "ai", "content": "2"}),
        (4, {"type": "ai", "content": "3"}),
        (5, {"type": "ai", "content": "4"}),
    ]


async def test_finished_inline_runs_expire_without_clear_or_a_new_run():
    buffer = MemoryRunBuffer(ttl_seconds=0.02)
    run_id = await buffer.open("session")
    key = run_buffer_key("session", run_id)
    await asyncio.sleep(0.04)
    assert await buffer.exists(key), "TTL must not kill a live run with no output"
    await buffer.finish(key)
    assert await buffer.latest_run_id("session") == run_id
    await asyncio.sleep(0.04)
    assert await buffer.latest_run_id("session") is None
    assert not await buffer.exists(key)
    with pytest.raises(RunCursorExpired):
        await buffer.read(key, 0)


async def test_inline_subscribers_get_independent_cursors():
    buffer = MemoryRunBuffer()
    key = run_buffer_key("session", await buffer.open("session"))
    a, b = [asyncio.create_task(buffer.read_wait(key, 0)) for _ in range(2)]
    await asyncio.sleep(0)
    await buffer.append(key, {"type": "tool"})
    expected = [(1, {"type": "tool"})]
    assert await asyncio.wait_for(asyncio.gather(a, b), timeout=1) == [expected, expected]

    tail = asyncio.create_task(buffer.read_wait(key, 1))
    await asyncio.sleep(0)
    await buffer.finish(key)
    assert await asyncio.wait_for(tail, timeout=1) == []


async def test_redis_lock_excludes_a_second_worker_until_ttl_expires():
    redis = FakeRedis()
    a = RedisRunLock(redis, prefix="test:", ttl_seconds=120, owner="a")
    b = RedisRunLock(redis, prefix="test:", ttl_seconds=120, owner="b")
    assert await a.acquire("session") is True
    assert await b.acquire("session") is False
    redis.advance(121)
    assert await b.acquire("session") is True
    assert await a.renew("session") is False
    await a.release("session")
    assert await b.held("session") is True
    await b.release("session")
    assert await a.held("session") is False
