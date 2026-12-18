"""Distributed RunHub and worker transport contracts."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.db.models import AgentSession, ExecutionRun
from ai_coding_harness.server import execution_lifecycle, job_delivery
from ai_coding_harness.server.agent_worker import AgentWorker
from ai_coding_harness.server.distributed_runs import DistributedRunHub
from ai_coding_harness.server.run_queue import ChatJob, RedisRunQueue, ResumeJob
from ai_coding_harness.server.run_store import run_buffer_key
from ai_coding_harness.server.runs import RunAccess, RunHub, RunInProgress
from tests.memory_run_store import MemoryRunBuffer, MemoryRunLock
from tests.postgres_database import PostgresTestDatabase, postgres_url


class _Queue:
    def __init__(self) -> None:
        self.reserved: set[str] = set()
        self.jobs: list[dict] = []

    async def has_job(self, session_id: str) -> bool:
        return session_id in self.reserved

    async def reserve(self, session_id: str) -> bool:
        if session_id in self.reserved:
            return False
        self.reserved.add(session_id)
        return True

    async def publish(self, job) -> bool:
        if not await self.reserve(job.session_id):
            return False
        self.jobs.append(job)
        return True

    async def release_marker(self, session_id: str) -> None:
        self.reserved.discard(session_id)


async def test_worker_claims_database_execution_without_output_and_does_not_replay():
    settings = Settings(_env_file=None, database_url=postgres_url())
    database = PostgresTestDatabase(settings)
    await database.prepare()
    public_id = str(uuid4())
    execution_id, abandoned_id, logical_id = (uuid4().hex for _ in range(3))
    buffer = MemoryRunBuffer()
    calls = []

    class Service:
        async def chat(self, session, message):
            async with database.session() as db:
                row = await db.get(ExecutionRun, execution_id)
                assert row.status == "running"
            calls.append(message)
            yield {"type": "ai", "content": "hello"}
            yield {"type": "done"}

    try:
        async with database.session() as db:
            owner = AgentSession(public_id=public_id)
            db.add(owner)
            await db.flush()
            job_delivery.stage(
                db, execution_id=execution_id, session_id=owner.id, thread_id=public_id,
                run_id=logical_id, execution_type="chat", payload={"message": "hello"},
            )
            db.add(ExecutionRun(
                id=abandoned_id, session_id=owner.id, run_id=logical_id, thread_id=public_id,
                status="running", execution_type="chat", created_at=datetime.now(UTC),
            ))
        runs = RunHub(Service(), buffer=buffer, lock=MemoryRunLock())
        queue = SimpleNamespace(ack=AsyncMock())
        worker = AgentWorker(
            settings=settings, runs=runs, queue=queue, database=database,
            session_loader=AsyncMock(return_value=SimpleNamespace(public_id=public_id)),
        )
        job = ChatJob(session_id=public_id, run_id=logical_id, execution_id=execution_id, message="hello")
        assert not await runs.has_run(public_id, execution_id)
        await worker._execute(job, asyncio.Semaphore(0))
        await worker._execute(job, asyncio.Semaphore(0))
        assert calls == ["hello"]
        assert queue.ack.await_count == 2
        assert [frame["type"] async for _, frame in runs.subscribe(public_id, run_id=execution_id)] == ["ai", "done"]
        await execution_lifecycle.reconcile_abandoned(database)
        async with database.session() as db:
            assert (await db.get(ExecutionRun, execution_id)).status == "completed"
            assert (await db.get(ExecutionRun, abandoned_id)).status == "interrupted"
    finally:
        await database.dispose()

@pytest.mark.asyncio
async def test_distributed_start_enqueues_without_creating_output() -> None:
    queue = _Queue()
    hub = DistributedRunHub(
        SimpleNamespace(),
        queue=queue,
        buffer=MemoryRunBuffer(),
        lock=MemoryRunLock(),
    )

    run_id = await hub.start(
        "session-1",
        SimpleNamespace(public_id="session-1"),
        "hello",
    )

    assert not await hub._buffer.exists("session-1")
    [job] = queue.jobs
    assert isinstance(job, ChatJob)
    assert job.message == "hello"
    assert job.session_id == "session-1"
    assert job.execution_id == run_id and job.run_id != run_id
    assert await hub.is_running("session-1")

    with pytest.raises(RunInProgress):
        await hub.start(
            "session-1",
            SimpleNamespace(public_id="session-1"),
            "duplicate",
        )


async def test_gateway_uses_shared_state_and_cancel_fallbacks():
    buffer, lock = MemoryRunBuffer(), MemoryRunLock()
    lock.cross_process = True
    gateway = DistributedRunHub(SimpleNamespace(), queue=_Queue(), buffer=buffer, lock=lock)
    assert isinstance(gateway, RunAccess)
    assert not isinstance(gateway, RunHub)
    assert not await gateway.cancel("session-1")

    execution_id = await buffer.open("session-1")
    key = run_buffer_key("session-1", execution_id)
    await lock.acquire("session-1")
    assert await gateway.is_running("session-1")
    assert await gateway.cancel("session-1")
    assert await buffer.cancel_requested(key)
    await buffer.finish(key)
    assert not await gateway.is_running("session-1")
    assert not await gateway.cancel("session-1")


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.stream: list[tuple[str, dict]] = []
        self.acked: list[str] = []

    async def set(self, key, value, **_kwargs):
        if key in self.values:
            return None
        self.values[key] = value
        return True

    async def exists(self, key):
        return int(key in self.values)

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)

    async def xadd(self, stream, fields):
        self.stream.append((stream, fields))
        return f"1-{len(self.stream)}"

    async def eval(self, script, key_count, stream, marker, dedup, payload, ttl):
        if dedup in self.values:
            return 1
        if marker in self.values:
            return 0
        await self.xadd(stream, {"job": payload})
        self.values[dedup] = self.values[marker] = "1"
        return 1

    async def xgroup_create(self, *_args, **_kwargs):
        return True

    async def xautoclaim(self, *_args, **_kwargs):
        return ["0-0", []]

    async def xreadgroup(self, *_args, **_kwargs):
        if not self.stream:
            return []
        stream = self.stream.pop(0)
        return [[stream[0], [("1-1", stream[1])]]]

    async def xack(self, _stream, _group, message_id):
        self.acked.append(message_id)


async def test_resume_dispatch_keeps_the_original_run_and_opens_a_new_stream():
    redis = _Redis()
    queue = RedisRunQueue(redis, prefix="harness:")
    buffer = MemoryRunBuffer()
    hub = DistributedRunHub(SimpleNamespace(), queue=queue, buffer=buffer, lock=MemoryRunLock())
    session = SimpleNamespace(public_id="session-1", request_actor_id=3)
    first = await hub.start(session.public_id, session, "hello")
    chat = await queue.claim(consumer="w1")
    assert isinstance(chat, ChatJob)
    await queue.ack(session_id=session.public_id, message_id=chat.message_id)
    await buffer.append(f"{session.public_id}:{first}", {"type": "done"})
    await buffer.finish(f"{session.public_id}:{first}")

    resumed = await hub.start_resume(
        session, interrupt_id="interrupt", decision="allow", logical_run_id=chat.run_id,
    )
    resume = await queue.claim(consumer="w1")
    assert isinstance(resume, ResumeJob)
    assert resume.run_id == chat.run_id
    assert resume.execution_id == resumed != first
    assert resume.actor_id == chat.actor_id == 3
    assert (resume.interrupt_id, resume.decision) == ("interrupt", "allow")
    assert await hub.is_run_finished(session.public_id, first)
    assert not await hub.has_run(session.public_id, resumed)


async def test_worker_decodes_already_queued_legacy_resume():
    queue = RedisRunQueue(_Redis(), prefix="harness:")
    job = await queue._decode(
        message_id=b"1-1", fields={b"job": b'{"session_id":"s","run_id":"old","approval":["i","deny"]}'},
    )
    assert job == ResumeJob(
        session_id="s", run_id="old", execution_id="old", interrupt_id="i", decision="deny", message_id="1-1",
    )


@pytest.mark.asyncio
async def test_redis_queue_deduplicates_session_and_acks_job() -> None:
    redis = _Redis()
    queue = RedisRunQueue(
        redis,
        prefix="harness:",
        stream="jobs",
        group="workers",
    )

    assert await queue.enqueue(session_id="s1", message="hello")
    assert not await queue.enqueue(session_id="s1", message="duplicate")
    job = await queue.claim(consumer="w1", block_ms=1)

    assert job is not None
    assert job.session_id == "s1"
    assert job.message == "hello"
    await queue.ack(session_id="s1", message_id=job.message_id)
    assert redis.acked == ["1-1"]
    assert not await queue.has_job("s1")


@pytest.mark.asyncio
async def test_claimed_active_job_is_not_reclaimed_while_heartbeat_exists() -> None:
    class _ActiveRedis(_Redis):
        async def set(self, key, value, **kwargs):
            self.values[key] = value
            return True

        async def xautoclaim(self, *_args, **_kwargs):
            return [
                "0-0",
                [
                    (
                        "1-1",
                        {
                            b"job": (
                                b'{"session_id":"s1","message":"hello",'
                                b'"clarification_id":null,"choice":null,"answers":null}'
                            )
                        },
                    )
                ],
            ]

    redis = _ActiveRedis()
    queue = RedisRunQueue(
        redis,
        prefix="harness:",
        stream="jobs",
        group="workers",
    )
    await queue.activate("s1", consumer="worker-old")

    assert await queue.claim(consumer="worker-new", block_ms=1) is None


@pytest.mark.asyncio
async def test_worker_starts_run_and_acks_completed_job() -> None:
    class _WorkerQueue:
        def __init__(self):
            self.acked = False
            self.given = False

        async def claim(self, **_kwargs):
            if self.given:
                await asyncio.sleep(0)
                return None
            self.given = True
            return ChatJob(
                message_id="1-1",
                session_id="s1", run_id=None, execution_id=None,
                message="hello",
            )

        async def ack(self, **_kwargs):
            self.acked = True

    class _Runs:
        def __init__(self):
            self.started = False
            self.waited = False

        async def execute_job(self, _session, job):
            self.started = isinstance(job, ChatJob)

        async def wait(self, _session_id):
            self.waited = True

        async def fail_external_run(self, *_args):
            raise AssertionError("worker should succeed")

    queue = _WorkerQueue()
    runs = _Runs()

    async def load_session(_session_id):
        return SimpleNamespace(public_id="s1")

    worker = AgentWorker(
        settings=Settings(_env_file=None, agent_worker_concurrency=1, run_poll_interval_seconds=0.01),
        runs=runs,  # type: ignore[arg-type]
        queue=queue,  # type: ignore[arg-type]
        session_loader=load_session,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    for _ in range(100):
        if queue.acked:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=2)

    assert runs.started and runs.waited and queue.acked


@pytest.mark.asyncio
async def test_worker_redis_claim_retry_caps_resets_and_stops(caplog):
    from redis.exceptions import ConnectionError, TimeoutError

    stop = asyncio.Event()
    results = iter((TimeoutError(), ConnectionError(), TimeoutError(), None, TimeoutError(), None))
    calls = 0

    async def claim(**kwargs):
        nonlocal calls
        calls += 1
        result = next(results)
        if calls == 6:
            stop.set()
        if isinstance(result, Exception):
            raise result
        return result

    worker = AgentWorker(
        settings=Settings(_env_file=None, worker_redis_retry_initial_seconds=0.005,
                          worker_redis_retry_max_seconds=0.010),
        queue=SimpleNamespace(claim=claim), runs=None, session_loader=None,
    )
    await asyncio.wait_for(worker.run(stop), timeout=1)
    warnings = [record for record in caplog.records if "Redis 领取任务失败" in record.msg]
    assert [record.args[0] for record in warnings] == [0.005, 0.01, 0.01, 0.005]
    assert all(record.exc_info for record in warnings)
    assert calls == 6


@pytest.mark.asyncio
async def test_worker_can_stop_during_redis_claim_retry():
    from redis.exceptions import TimeoutError

    stop = asyncio.Event()

    async def claim(**kwargs):
        asyncio.get_running_loop().call_soon(stop.set)
        raise TimeoutError()

    worker = AgentWorker(
        settings=Settings(_env_file=None, worker_redis_retry_initial_seconds=30),
        queue=SimpleNamespace(claim=claim), runs=None, session_loader=None,
    )
    await asyncio.wait_for(worker.run(stop), timeout=1)


@pytest.mark.asyncio
async def test_worker_does_not_retry_redis_authentication_errors():
    from redis.exceptions import AuthenticationError

    async def claim(**kwargs):
        raise AuthenticationError("invalid credentials")

    worker = AgentWorker(
        settings=Settings(_env_file=None), queue=SimpleNamespace(claim=claim),
        runs=None, session_loader=None,
    )
    with pytest.raises(AuthenticationError):
        await asyncio.wait_for(worker.run(asyncio.Event()), timeout=1)


@pytest.mark.asyncio
async def test_reclaimed_job_with_durable_output_interruption_is_not_executed_again():
    from unittest.mock import AsyncMock

    session = SimpleNamespace(public_id="session")
    runs = SimpleNamespace(
        is_run_finished=AsyncMock(return_value=False),
        is_output_interrupted=AsyncMock(return_value=True),
        execute_job=AsyncMock(),
    )
    queue = SimpleNamespace(ack=AsyncMock())
    worker = AgentWorker(
        settings=Settings(_env_file=None), queue=queue, runs=runs,
        session_loader=AsyncMock(return_value=session),
    )
    await worker._execute(
        ChatJob(message_id="1-0", session_id="session", message="request", run_id="turn", execution_id="run", reclaimed=True),
        asyncio.Semaphore(0),
    )
    runs.is_output_interrupted.assert_awaited_once_with(session, "run")
    runs.execute_job.assert_not_awaited()
    queue.ack.assert_awaited_once_with(session_id="session", message_id="1-0")



async def test_redis_lost_resume_ack_reuses_the_output_and_job():
    class AmbiguousRedis(_Redis):
        async def eval(self, script, key_count, stream, marker, dedup, payload, ttl):
            assert key_count == 3 and "XADD" in script
            if dedup in self.values:
                return 1
            if marker in self.values:
                return 0
            await self.xadd(stream, {"job": payload})
            self.values[dedup] = self.values[marker] = "1"
            raise TimeoutError("reply lost after publish")

    redis = AmbiguousRedis()
    buffer = MemoryRunBuffer()
    hub = DistributedRunHub(SimpleNamespace(), queue=RedisRunQueue(redis, prefix="h:"),
                            buffer=buffer, lock=MemoryRunLock())
    session = SimpleNamespace(public_id="session")
    args = {"interrupt_id": "pause", "decision": "allow", "logical_run_id": "turn", "execution_id": "resume"}
    with pytest.raises(TimeoutError):
        await hub.start_resume(session, **args)
    await buffer.append("session:resume", {"type": "ai", "content": "started"})
    assert await hub.start_resume(session, **args) == "resume"
    assert len(redis.stream) == 1
    assert (await buffer.read("session:resume", 0))[0][1]["content"] == "started"


@pytest.mark.parametrize("failure", ["missing", "preparation", "redis"])
async def test_resume_worker_failure_finalization_and_reclaim(failure):
    from unittest.mock import AsyncMock

    from redis.exceptions import ConnectionError as RedisConnectionError

    runs = SimpleNamespace(
        is_run_finished=AsyncMock(return_value=False),
        fail_resume_execution=AsyncMock(), fail_external_run=AsyncMock(),
        execute_job=AsyncMock(), wait=AsyncMock(),
    )
    loader = AsyncMock(return_value=SimpleNamespace(public_id="session"))
    if failure == "missing":
        loader.return_value = None
    elif failure == "preparation":
        loader.side_effect = RuntimeError("workspace preparation failed")
    else:
        loader.side_effect = RedisConnectionError("Redis unavailable")
    queue = SimpleNamespace(ack=AsyncMock())
    worker = AgentWorker(settings=Settings(_env_file=None), runs=runs, queue=queue, session_loader=loader)
    job = ResumeJob(session_id="session", run_id="turn", execution_id="execution",
                    message_id="1-0", interrupt_id="pause", decision="allow")
    slots = asyncio.Semaphore(0)
    await worker._execute(job, slots)
    assert slots._value == 1
    runs.execute_job.assert_not_awaited()
    if failure == "redis":
        runs.fail_resume_execution.assert_not_awaited()
        queue.ack.assert_not_awaited()
    else:
        runs.fail_resume_execution.assert_awaited_once_with(job)
        runs.fail_external_run.assert_awaited_once()
        queue.ack.assert_awaited_once_with(session_id="session", message_id="1-0")
