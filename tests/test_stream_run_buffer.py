"""RunOutput contract and distributed handoff against an isolated Redis."""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest
from ai_coding_harness.config import Settings
from ai_coding_harness.server.run_store import RedisRunLock, RunCursorExpired, run_buffer_key
from ai_coding_harness.server.runs import RunHub
from redis.asyncio import Redis

from ai_coding_harness.server.agent_worker import AgentWorker
from ai_coding_harness.server.distributed_runs import DistributedRunHub
from ai_coding_harness.server.run_queue import RedisRunQueue
from ai_coding_harness.server.stream_run_buffer import RedisStreamRunBuffer


@pytest.fixture
async def redis_namespace():
    url = os.environ.get("HARNESS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set HARNESS_TEST_REDIS_URL to an isolated Redis test instance")
    redis = Redis.from_url(url)
    prefix = f"test-output:{uuid.uuid4().hex}:"
    try:
        yield redis, prefix
    finally:
        keys = [key async for key in redis.scan_iter(match=f"{prefix}*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()


async def test_distributed_output_can_resume_from_each_gateway(redis_namespace):
    redis, prefix = redis_namespace
    queue = RedisRunQueue(redis, prefix=prefix)

    def new_buffer():
        return RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=10)

    release = asyncio.Event()

    class Service:
        async def chat(self, *_):
            yield {"type": "ai", "content": "first"}
            await release.wait()
            yield {"type": "ai", "content": "second"}
            yield {"type": "done"}

    session = SimpleNamespace(public_id="session-1")
    lock = RedisRunLock(redis, prefix=prefix)
    gateway = DistributedRunHub(Service(), queue=queue, buffer=new_buffer(), lock=lock)
    other_gateway = DistributedRunHub(Service(), queue=queue, buffer=new_buffer(), lock=lock)
    run_id = await gateway.start(session.public_id, session, "hello")
    assert run_id and await other_gateway.latest_run_id(session.public_id) == run_id

    async def load_session(_):
        return session

    worker_hub = RunHub(Service(), buffer=new_buffer(), lock=RedisRunLock(redis, prefix=prefix))
    worker = AgentWorker(
        settings=Settings(_env_file=None),
        runs=worker_hub,
        queue=queue,
        session_loader=load_session,
    )
    job = await queue.claim(consumer=worker.consumer, block_ms=1)
    assert job is not None and job.run_id == run_id
    task = asyncio.create_task(worker._execute(job, asyncio.Semaphore(0)))

    stream = other_gateway.subscribe(session.public_id, run_id=run_id)
    try:
        assert (await asyncio.wait_for(anext(stream), 3))[0] == 1
        release.set()
        assert [seq async for seq, _ in stream] == [2, 3]
        await asyncio.wait_for(task, 3)
    finally:
        release.set()
        await stream.aclose()
        await worker_hub.shutdown()
        await asyncio.gather(task, return_exceptions=True)

    newer = await gateway.start(session.public_id, session, "next")
    assert newer and newer != run_id
    assert [seq async for seq, _ in gateway.subscribe(session.public_id, 1, run_id=run_id)] == [2, 3]
    assert [seq async for seq, _ in other_gateway.subscribe(session.public_id, 2, run_id=run_id)] == [3]
    assert not await other_gateway.has_run("other-session", run_id)


async def test_trimmed_cursor_reports_expiration(redis_namespace):
    redis, prefix = redis_namespace
    buffer = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    run = await buffer.open("session")
    key = run_buffer_key("session", run)
    for _ in range(4):
        await buffer.append(key, {"type": "ai", "content": "text"})
    with pytest.raises(RunCursorExpired):
        await buffer.read(key, 1)
    assert [seq for seq, _ in await buffer.read(key, 2)] == [3, 4]


async def test_retry_reuses_append_id_after_redis_commits_and_reply_is_lost(monkeypatch):
    from redis.exceptions import ConnectionError
    from ai_coding_harness.server import stream_run_buffer

    class LostReply:
        def __init__(self):
            self.dedup = {}
            self.frames = []
            self.calls = []

        async def eval(self, script, numkeys, state, frames, latest, operation, limit, payload, ttl, run, dedup_ttl):
            assert numkeys == 4 and all("{session}" in key for key in (state, frames, latest, operation))
            self.calls.append(operation)
            if operation in self.dedup:
                return self.dedup[operation]
            self.frames.append(payload)
            self.dedup[operation] = len(self.frames)
            if len(self.frames) == 1:
                raise ConnectionError("reply was lost after commit")
            return len(self.frames)

    monkeypatch.setattr(stream_run_buffer, "_APPEND_RETRY_DELAYS", (0,))
    redis = LostReply()
    output = RedisStreamRunBuffer(redis, prefix="test:", ttl_seconds=30, max_frames=100)
    key = run_buffer_key("session", "run")
    frame = {"type": "ai", "content": "same"}
    assert await output.append(key, frame) == 1
    assert await output.append(key, frame) == 2
    assert len(redis.frames) == 2 and redis.frames[0] == redis.frames[1]
    assert redis.calls[0] == redis.calls[1] != redis.calls[2]


async def test_actual_lua_deduplicates_after_reply_loss_even_if_run_closed(redis_namespace, monkeypatch):
    from redis.exceptions import TimeoutError
    from ai_coding_harness.server import stream_run_buffer

    redis, prefix = redis_namespace
    original = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=10)
    key = run_buffer_key("session", await original.open("session"))

    class LostReply:
        first = True

        async def eval(self, *args):
            result = await redis.eval(*args)
            if self.first:
                self.first = False
                await original.finish(key)
                raise TimeoutError("reply lost")
            return result

    monkeypatch.setattr(stream_run_buffer, "_APPEND_RETRY_DELAYS", (0,))
    wrapped = RedisStreamRunBuffer(LostReply(), prefix=prefix, ttl_seconds=30, max_frames=10)
    frame = {"type": "ai", "content": "once"}
    assert await wrapped.append(key, frame) == 1
    assert await original.read(key, 0) == [(1, frame)]
    with pytest.raises(RunCursorExpired):
        await wrapped.append(key, frame)


async def test_append_retry_is_bounded_and_does_not_retry_authentication(monkeypatch):
    from unittest.mock import AsyncMock
    from redis.exceptions import AuthenticationError, TimeoutError
    from ai_coding_harness.server import stream_run_buffer
    from ai_coding_harness.server.run_store import RunOutputUnavailable

    monkeypatch.setattr(stream_run_buffer, "_APPEND_RETRY_DELAYS", (0, 0, 0))
    redis = SimpleNamespace(eval=AsyncMock(side_effect=TimeoutError("network")))
    output = RedisStreamRunBuffer(redis, prefix="test:", ttl_seconds=30, max_frames=10)
    key = run_buffer_key("session", "run")
    with pytest.raises(RunOutputUnavailable):
        await output.append(key, {"type": "done"})
    assert redis.eval.await_count == 4
    redis.eval.reset_mock()
    redis.eval.side_effect = AuthenticationError("rejected")
    with pytest.raises(AuthenticationError):
        await output.append(key, {"type": "done"})
    redis.eval.assert_awaited_once()
