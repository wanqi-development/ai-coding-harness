"""RunOutput contract and distributed handoff against an isolated Redis."""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import text

from ai_coding_harness.api.routes import chat as chat_route
from ai_coding_harness.config import Settings
from ai_coding_harness.core.interrupts import InterruptKind
from ai_coding_harness.db.dao import interrupts
from ai_coding_harness.db.models import AgentSession, ExecutionRun, TurnInterrupt
from ai_coding_harness.server import execution_lifecycle, job_delivery
from ai_coding_harness.server.agent_worker import AgentWorker
from ai_coding_harness.server.execution_lock import RedisRunLock
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.interrupts import service as interrupt_service
from ai_coding_harness.server.run_queue import ChatJob, RedisRunQueue, ResumeJob
from ai_coding_harness.server.run_store import RunCursorExpired, run_buffer_key
from ai_coding_harness.server.stream_run_buffer import RedisStreamRunBuffer
from ai_coding_harness.server.worker_runs import WorkerRunHub
from tests.interrupt_helpers import submit_choice
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.run_fakes import chat_job
from tests.session_cache_fake import StubSessionCache
from tests.test_chat_stream_route import _Client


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


@pytest.fixture
async def execution_database():
    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    try:
        yield database
    finally:
        await database.dispose()


@pytest.mark.parametrize("loss", [False, True], ids=["renew", "lost"])
async def test_worker_lease_covers_preparation_execution_and_recovery(redis_namespace, execution_database, loss):
    redis, prefix = redis_namespace
    database = execution_database
    queue = RedisRunQueue(redis, prefix=prefix)
    ttl = 4
    lock = RedisRunLock(redis, prefix=prefix, ttl_seconds=ttl)
    other = RedisRunLock(redis, prefix=prefix, ttl_seconds=ttl)
    preparing, start, running, finish = (asyncio.Event() for _ in range(4))
    job = chat_job(str(uuid.uuid4()), "hold")
    parallel = chat_job(str(uuid.uuid4()), "independent")
    key = f"{prefix}run:{job.session_id}:lock"
    async with database.session() as db:
        for item in (job, parallel):
            owner = AgentSession(public_id=uuid.UUID(item.session_id))
            db.add(owner)
            await db.flush()
            job_delivery.stage(
                db, execution_id=item.execution_id, session_id=owner.id, thread_id=item.session_id,
                run_id=item.run_id, execution_type="chat", payload={"message": item.message},
            )

    async def load(session_id):
        preparing.set()
        await start.wait()
        return SimpleNamespace(public_id=session_id)

    class Service:
        async def chat(self, session, message):
            if session.public_id == job.session_id:
                running.set()
                await finish.wait()
            yield {"type": "done"}

    def worker_for(locks):
        hub = WorkerRunHub(
            Service(), buffer=RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=10),
            lock=locks, poll_interval=30,
        )
        return AgentWorker(
            settings=Settings(_env_file=None), runs=hub, queue=queue, session_loader=load, database=database,
        )

    worker, contender = worker_for(lock), worker_for(other)
    task = asyncio.create_task(worker._execute_durable(database, job))
    try:
        await asyncio.wait_for(preparing.wait(), 5)
        assert await other.held(job.session_id)
        assert database._engine.pool.checkedout() == 0
        assert not await contender._execute_durable(database, job)
        await execution_lifecycle.reconcile_abandoned(database, other)
        start.set()
        await asyncio.wait_for(running.wait(), 5)
        assert database._engine.pool.checkedout() == 0
        assert await asyncio.wait_for(contender._execute_durable(database, parallel), 3)
        async with database.session() as db:
            assert (await db.get(ExecutionRun, parallel.execution_id)).status == "completed"
        assert not task.done()
        # The former dedicated NullPool connection was invisible to checkedout().
        async with database.session() as db:
            assert not await db.scalar(text("""
                SELECT EXISTS (
                    SELECT FROM pg_locks
                    WHERE locktype = 'advisory' AND granted AND objsubid = 1
                      AND (classid::bigint << 32 | objid::bigint) = hashtextextended(:key, 0)
                )
            """), {"key": f"execution:{job.session_id}"})
        if loss:
            await redis.set(key, "successor", xx=True, ex=10)
            assert not await asyncio.wait_for(task, 3)
            assert await redis.get(key) == b"successor"
            await execution_lifecycle.reconcile_abandoned(database, other)
            async with database.session() as db:
                assert (await db.get(ExecutionRun, job.execution_id)).status == "running"
            await redis.delete(key)
            await execution_lifecycle.reconcile_abandoned(database, other)
        else:
            await asyncio.sleep(ttl + 0.2)
            assert not await contender._execute_durable(database, job)
            finish.set()
            assert await asyncio.wait_for(task, 3)
        assert not await other.held(job.session_id)
        async with database.session() as db:
            assert (await db.get(ExecutionRun, job.execution_id)).status == ("interrupted" if loss else "completed")
        assert await contender._execute_durable(database, job)
    finally:
        start.set()
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
        await worker._runs.shutdown()
        await contender._runs.shutdown()


async def test_sweeper_rechecks_status_after_acquiring_lease(redis_namespace, execution_database, monkeypatch):
    redis, prefix = redis_namespace
    lock = RedisRunLock(redis, prefix=prefix)
    job = chat_job(str(uuid.uuid4()), "queued again")
    async with execution_database.session() as db:
        owner = AgentSession(public_id=uuid.UUID(job.session_id))
        db.add(owner)
        await db.flush()
        db.add(ExecutionRun(
            id=job.execution_id, session_id=owner.id, thread_id=job.session_id, run_id=job.run_id,
            status="running", execution_type="chat", created_at=datetime.now(UTC),
        ))
    acquire = lock.acquire

    async def requeue_before_acquire(session_id, *, on_lost):
        async with execution_database.session() as db:
            (await db.get(ExecutionRun, job.execution_id)).status = "queued"
        return await acquire(session_id, on_lost=on_lost)

    monkeypatch.setattr(lock, "acquire", requeue_before_acquire)
    await execution_lifecycle.reconcile_abandoned(execution_database, lock)
    async with execution_database.session() as db:
        assert (await db.get(ExecutionRun, job.execution_id)).status == "queued"
    assert not await lock.held(job.session_id)


@pytest.mark.parametrize(
    ("execution_type", "cancel"), [("chat", False), ("chat", True), ("resume", False)],
    ids=["chat-complete", "chat-cancel", "resume-complete"],
)
async def test_distributed_output_can_resume_from_each_gateway(
    redis_namespace, execution_database, execution_type, cancel, monkeypatch,
):
    redis, prefix = redis_namespace
    queue = RedisRunQueue(redis, prefix=prefix)

    def new_buffer():
        return RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=10)

    release = asyncio.Event()

    class Service:
        async def chat(self, *_):
            assert execution_type == "chat"
            async for frame in self.output():
                yield frame

        async def resume_interrupt(self, active_session, interrupt_id, decision):
            assert execution_type == "resume" and (interrupt_id, decision) == (pending_id, "allow")
            async with execution_database.session() as db:
                row = await db.get(TurnInterrupt, interrupt_id)
                assert row.session_id == active_session.db_id and row.graph_interrupt_id == "checkpoint"
                assert await interrupt_service.begin_resume(db, row=row, choice=decision) is not None
            async for frame in self.output():
                if frame["type"] == "done":
                    async with execution_database.session() as db:
                        row = await db.get(TurnInterrupt, interrupt_id)
                        await interrupt_service.finish_request(db, row=row)
                yield frame

        async def output(self):
            yield {"type": "ai", "content": "first"}
            await release.wait()
            yield {"type": "ai", "content": "second"}
            yield {"type": "done"}

    async with execution_database.session() as db:
        owner = AgentSession(public_id=uuid.uuid4())
        db.add(owner)
        await db.flush()
    session = SimpleNamespace(public_id=str(owner.public_id), db_id=owner.id)
    lock = RedisRunLock(redis, prefix=prefix)
    gateway = GatewayRunHub(queue=queue, buffer=new_buffer(), lock=lock, database=execution_database)
    other_gateway = GatewayRunHub(
        queue=queue, buffer=new_buffer(), lock=lock, database=execution_database,
    )
    run_id, logical_id = uuid.uuid4().hex, uuid.uuid4().hex
    pending_id = None
    async with execution_database.session() as db:
        if execution_type == "resume":
            pending = await interrupts.create_or_get_interrupt(
                db, session_id=session.db_id, run_id=logical_id, execution_id=uuid.uuid4().hex,
                kind=InterruptKind.GIT_APPROVAL, thread_id=session.public_id, request_hash="git",
                payload={"options": [{"id": "allow"}], "action": "", "details": {}},
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
            pending_id = pending.id
            await interrupts.bind_checkpoint(
                db, session_id=session.db_id, interrupt_id=pending.id,
                graph_interrupt_id="checkpoint", continuation={},
            )
            run_id = await submit_choice(db, pending, "allow")
        else:
            job_delivery.stage(
                db, execution_id=run_id, session_id=session.db_id, thread_id=session.public_id,
                run_id=logical_id, execution_type="chat", payload={"message": "hello"},
            )
    assert await job_delivery.deliver(execution_database, gateway, run_id)
    async with execution_database.session() as db:
        assert (await db.get(ExecutionRun, run_id)).status == "queued"
    assert await other_gateway.latest_run_id(session.public_id) == run_id
    assert not await other_gateway.has_run(session.public_id, run_id)

    async def load_session(_):
        return session

    worker_hub = WorkerRunHub(Service(), buffer=new_buffer(), lock=RedisRunLock(redis, prefix=prefix))
    worker = AgentWorker(
        settings=Settings(_env_file=None),
        runs=worker_hub,
        queue=queue,
        session_loader=load_session,
        database=execution_database,
    )
    job = await queue.claim(consumer=worker.consumer, block_ms=1)
    assert isinstance(job, ResumeJob if execution_type == "resume" else ChatJob)
    assert job.execution_id == run_id and job.run_id == logical_id
    original_ack = queue.ack

    async def ack_after_finalization(**kwargs):
        assert not await lock.held(session.public_id)
        async with execution_database.session() as db:
            assert (await db.get(ExecutionRun, run_id)).status == ("cancelled" if cancel else "completed")
        frames = await new_buffer().read(run_buffer_key(session.public_id, run_id), 0)
        assert frames[-1][1]["type"] == "done"
        await original_ack(**kwargs)

    monkeypatch.setattr(queue, "ack", ack_after_finalization)
    task = asyncio.create_task(worker._execute(job, asyncio.Semaphore(0)))

    def app_for(hub):
        app = FastAPI()
        app.include_router(chat_route.router)
        app.state.runs = hub
        app.state.database = execution_database
        app.state.session_cache = StubSessionCache({session.public_id: session})
        return app

    first_frame = asyncio.Event()
    reconnect_started = asyncio.Event()

    class DisconnectAfterFirstFrame(_Client):
        async def _send(self, message):
            await super()._send(message)
            if b"id: 1\r\n" in message.get("body", b""):
                first_frame.set()

        async def _receive(self):
            if not self._delivered:
                return await super()._receive()
            await first_frame.wait()
            return {"type": "http.disconnect"}

    class ReconnectingClient(_Client):
        async def _send(self, message):
            await super()._send(message)
            if message["type"] == "http.response.start":
                reconnect_started.set()

    path = f"/chat/{session.public_id}/stream"
    original = DisconnectAfterFirstFrame("GET", path, query=f"execution_id={run_id}")
    reconnected = ReconnectingClient("GET", path, query=f"execution_id={run_id}&after=1")
    reconnect = None
    try:
        await original.run(app_for(gateway))
        assert original.execution_id == run_id
        assert original.events == [{"id": "1", "event": "message", "data": {"type": "ai", "content": "first"}}]
        async with execution_database.session() as db:
            assert (await db.get(ExecutionRun, run_id)).status == "running"
        assert not await redis.exists(f"{prefix}output:{{{session.public_id}}}:{run_id}:state")
        reconnect = asyncio.create_task(reconnected.run(app_for(other_gateway)))
        await asyncio.wait_for(reconnect_started.wait(), 3)
        assert reconnected.status == 200
        if cancel:
            assert await other_gateway.cancel(session.public_id)
        else:
            release.set()
        await reconnect
        assert reconnected.execution_id == run_id
        assert [event["id"] for event in reconnected.events] == (["2"] if cancel else ["2", "3"])
        assert reconnected.events[-1]["data"] == (
            {"type": "done", "cancelled": True} if cancel else {"type": "done"}
        )
        await asyncio.wait_for(task, 3)
        async with execution_database.session() as db:
            assert (await db.get(ExecutionRun, run_id)).status == ("cancelled" if cancel else "completed")
            if pending_id is not None:
                pending = await db.get(TurnInterrupt, pending_id)
                assert (pending.status, pending.resume_execution_id) == ("completed", run_id)
        assert not await queue.has_job(session.public_id)
        assert await redis.xpending(f"{prefix}agent-jobs", "agent-workers") == {
            "pending": 0, "min": None, "max": None, "consumers": [],
        }
    finally:
        release.set()
        if reconnect is not None:
            reconnect.cancel()
            await asyncio.gather(reconnect, return_exceptions=True)
        await worker_hub.shutdown()
        await asyncio.gather(task, return_exceptions=True)

    if not cancel:
        newer = await gateway.publish_job(chat_job(session.public_id, "next"))
        assert newer and newer != run_id
        assert [seq async for seq, _ in gateway.subscribe(session.public_id, 1, run_id=run_id)] == [2, 3]
        assert [seq async for seq, _ in other_gateway.subscribe(session.public_id, 2, run_id=run_id)] == [3]
    assert not await other_gateway.has_run("other-session", run_id)


@pytest.mark.parametrize(
    "first",
    [
        ChatJob(session_id="session", run_id="turn", execution_id="first", message="hello"),
        ResumeJob(
            session_id="session", run_id="turn", execution_id="first",
            interrupt_id="approval", decision="allow",
        ),
    ],
    ids=["chat", "resume"],
)
async def test_real_redis_ambiguous_publish_and_stale_ack_keep_new_queue_marker(redis_namespace, first):
    redis, prefix = redis_namespace

    class LostReply:
        async def eval(self, *args):
            await redis.eval(*args)
            raise RedisTimeoutError("publish response lost")

    queue = RedisRunQueue(redis, prefix=prefix)
    with pytest.raises(RedisTimeoutError):
        await RedisRunQueue(LostReply(), prefix=prefix).publish(first)
    assert await queue.publish(first)
    assert await redis.xlen(f"{prefix}agent-jobs") == 1
    claimed = await queue.claim(consumer="worker", block_ms=1)
    assert claimed is not None
    assert claimed == replace(first, message_id=claimed.message_id)
    await queue.ack(session_id="session", message_id=claimed.message_id, execution_id="first")

    second = replace(first, run_id="next", execution_id="second")
    assert await queue.publish(second)
    await queue.ack(session_id="session", message_id=claimed.message_id, execution_id="first")
    assert await redis.get(f"{prefix}queued:session") == b"second"
    assert not await queue.publish(replace(second, execution_id="third"))


async def test_trimmed_cursor_reports_expiration(redis_namespace):
    redis, prefix = redis_namespace
    buffer = RedisStreamRunBuffer(redis, prefix=prefix, ttl_seconds=30, max_frames=2)
    key = run_buffer_key("session", "run")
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

        async def eval(self, script, numkeys, frames, latest, operation, limit, payload, ttl, run, dedup_ttl):
            assert numkeys == 3 and all("{session}" in key for key in (frames, latest, operation))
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
    key = run_buffer_key("session", "run")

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
    assert await original.read(key, 0) == [(1, frame), (2, {"type": "done"})]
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
