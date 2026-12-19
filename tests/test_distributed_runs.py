"""Gateway, Worker, and Redis transport contracts."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.db.models import AgentSession, ExecutionRun
from ai_coding_harness.server import execution_lifecycle, job_delivery
from ai_coding_harness.server.agent_worker import AgentWorker
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.run_queue import ChatJob, RedisRunQueue, ResumeJob
from ai_coding_harness.server.run_store import RunInProgress, run_buffer_key
from ai_coding_harness.server.worker_runs import WorkerRunHub
from tests.memory_run_store import MemoryRunBuffer, MemoryRunLock
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.run_fakes import chat_job


@pytest.fixture
async def worker_db():
    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    try:
        yield database
    finally:
        await database.dispose()


async def _stage(database, job):
    async with database.session() as db:
        owner = AgentSession(public_id=job.session_id)
        db.add(owner)
        await db.flush()
        job_delivery.stage(
            db, execution_id=job.execution_id, session_id=owner.id, thread_id=job.session_id,
            run_id=job.run_id, execution_type="chat" if isinstance(job, ChatJob) else "resume", payload={},
        )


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
        runs = WorkerRunHub(Service(), buffer=buffer, lock=MemoryRunLock())
        queue = SimpleNamespace(ack=AsyncMock())
        worker = AgentWorker(
            settings=settings, runs=runs, queue=queue, database=database,
            session_loader=AsyncMock(return_value=SimpleNamespace(public_id=public_id)),
        )
        job = ChatJob(session_id=public_id, run_id=logical_id, execution_id=execution_id, message="hello")
        output_key = run_buffer_key(public_id, execution_id)
        assert not await buffer.exists(output_key)
        await worker._execute(job, asyncio.Semaphore(0))
        await worker._execute(job, asyncio.Semaphore(0))
        assert calls == ["hello"]
        assert queue.ack.await_count == 2
        assert [frame["type"] for _, frame in await buffer.read(output_key, 0)] == ["ai", "done"]
        await execution_lifecycle.reconcile_abandoned(database, runs.execution_lock)
        async with database.session() as db:
            assert (await db.get(ExecutionRun, execution_id)).status == "completed"
            assert (await db.get(ExecutionRun, abandoned_id)).status == "interrupted"
    finally:
        await database.dispose()

@pytest.mark.asyncio
async def test_distributed_publish_enqueues_without_creating_output() -> None:
    queue = _Queue()
    hub = GatewayRunHub(
        queue=queue,
        buffer=MemoryRunBuffer(),
        lock=MemoryRunLock(),
    )

    run_id = await hub.publish_job(chat_job("session-1", "hello"))

    assert not await hub._buffer.exists("session-1")
    [job] = queue.jobs
    assert isinstance(job, ChatJob)
    assert job.message == "hello"
    assert job.session_id == "session-1"
    assert job.execution_id == run_id and job.run_id != run_id
    assert await hub.is_running("session-1")

    with pytest.raises(RunInProgress):
        await hub.publish_job(chat_job("session-1", "duplicate"))


async def test_gateway_uses_shared_state_and_cancel_fallbacks():
    buffer, lock = MemoryRunBuffer(), MemoryRunLock()
    lock.cross_process = True
    gateway = GatewayRunHub(queue=_Queue(), buffer=buffer, lock=lock)
    assert not isinstance(gateway, WorkerRunHub)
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

    async def eval(self, script, key_count, stream, marker, dedup, payload, ttl, *args):
        if 'XACK' in script:
            await self.xack(stream, payload, ttl)
            if self.values.get(marker) == args[0]:
                await self.delete(marker, dedup)
            return
        if dedup in self.values:
            return 1
        if marker in self.values:
            return 0
        await self.xadd(stream, {"job": payload})
        self.values[dedup] = "1"
        self.values[marker] = json.loads(payload)["execution_id"]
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
    hub = GatewayRunHub(queue=queue, buffer=buffer, lock=MemoryRunLock())
    session = SimpleNamespace(public_id="session-1", request_actor_id=3)
    first = await hub.publish_job(chat_job(session.public_id, "hello", actor_id=session.request_actor_id))
    chat = await queue.claim(consumer="w1")
    assert isinstance(chat, ChatJob)
    await queue.ack(session_id=session.public_id, message_id=chat.message_id, execution_id=chat.execution_id)
    await buffer.append(f"{session.public_id}:{first}", {"type": "done"})
    await buffer.finish(f"{session.public_id}:{first}")

    resumed = await hub.publish_job(ResumeJob(
        session_id=session.public_id, actor_id=session.request_actor_id, run_id=chat.run_id,
        execution_id=uuid4().hex, interrupt_id="interrupt", decision="allow",
    ))
    resume = await queue.claim(consumer="w1")
    assert isinstance(resume, ResumeJob)
    assert resume.run_id == chat.run_id
    assert resume.execution_id == resumed != first
    assert resume.actor_id == chat.actor_id == 3
    assert (resume.interrupt_id, resume.decision) == ("interrupt", "allow")
    assert await buffer.is_done(run_buffer_key(session.public_id, first))
    assert not await hub.has_run(session.public_id, resumed)


@pytest.mark.parametrize("payload", [
    {"session_id": "s", "run_id": "old", "approval": ["i", "deny"]},
    {"session_id": "s", "run_id": "old", "kind": "chat", "message": "missing id"},
    {"session_id": "s", "run_id": "r", "kind": "chat", "execution_id": "e", "choice": 0},
])
async def test_worker_rejects_invalid_jobs(payload):
    redis = _Redis()
    queue = RedisRunQueue(redis, prefix="harness:")
    assert await queue._decode(message_id=b"1-1", fields={b"job": json.dumps(payload)}) is None
    assert redis.acked == ["1-1"]


@pytest.mark.asyncio
async def test_redis_queue_deduplicates_session_and_acks_job() -> None:
    redis = _Redis()
    queue = RedisRunQueue(
        redis,
        prefix="harness:",
        stream="jobs",
        group="workers",
    )

    assert await queue.publish(chat_job("s1", "hello"))
    assert not await queue.publish(chat_job("s1", "duplicate"))
    job = await queue.claim(consumer="w1", block_ms=1)

    assert job is not None
    assert job.session_id == "s1"
    assert job.message == "hello"
    await queue.ack(session_id="s1", message_id=job.message_id, execution_id=job.execution_id)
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
                                b'"kind":"chat","run_id":"r","execution_id":"e"}'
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
async def test_worker_starts_run_and_acks_completed_job(worker_db) -> None:
    job = chat_job(str(uuid4()), 'hello')
    await _stage(worker_db, job)

    class _WorkerQueue:
        def __init__(self):
            self.acked = False
            self.given = False

        async def claim(self, **_kwargs):
            if self.given:
                await asyncio.sleep(0)
                return None
            self.given = True
            return job

        async def ack(self, **_kwargs):
            self.acked = True

    class _Runs:
        def __init__(self):
            self.started = False
            self.waited = False

        execution_lock = MemoryRunLock()

        async def execute_job(self, _session, job, *, finalize):
            await finalize('completed')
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
        session_loader=load_session, database=worker_db,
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
        queue=SimpleNamespace(claim=claim), runs=None, session_loader=None, database=AsyncMock(),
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
        queue=SimpleNamespace(claim=claim), runs=None, session_loader=None, database=AsyncMock(),
    )
    await asyncio.wait_for(worker.run(stop), timeout=1)


@pytest.mark.asyncio
async def test_worker_does_not_retry_redis_authentication_errors():
    from redis.exceptions import AuthenticationError

    async def claim(**kwargs):
        raise AuthenticationError("invalid credentials")

    worker = AgentWorker(
        settings=Settings(_env_file=None), queue=SimpleNamespace(claim=claim),
        runs=None, session_loader=None, database=AsyncMock(),
    )
    with pytest.raises(AuthenticationError):
        await asyncio.wait_for(worker.run(asyncio.Event()), timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["missing", "kind", "run"])
async def test_worker_requires_matching_execution(worker_db, mismatch):
    job = ResumeJob(session_id=str(uuid4()), run_id=uuid4().hex, execution_id=uuid4().hex,
                    message_id="1-0", interrupt_id="i", decision="allow")
    if mismatch != "missing":
        await _stage(worker_db, job)
        async with worker_db.session() as db:
            row = await db.get(ExecutionRun, job.execution_id)
            if mismatch == "kind":
                row.execution_type = "chat"
            else:
                row.run_id = uuid4().hex
    loader = AsyncMock()
    queue = SimpleNamespace(ack=AsyncMock())
    worker = AgentWorker(settings=Settings(_env_file=None), database=worker_db, queue=queue,
                         runs=SimpleNamespace(execution_lock=MemoryRunLock()), session_loader=loader)
    await worker._execute(job, asyncio.Semaphore(0))
    loader.assert_not_awaited()
    queue.ack.assert_awaited_once_with(session_id=job.session_id, message_id="1-0", execution_id=job.execution_id)
    async with worker_db.session() as db:
        row = await db.get(ExecutionRun, job.execution_id)
        assert row is None if mismatch == "missing" else row.status == "queuing"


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
    hub = GatewayRunHub(queue=RedisRunQueue(redis, prefix="h:"),
                            buffer=buffer, lock=MemoryRunLock())
    job = ResumeJob(
        session_id="session", run_id="turn", execution_id="resume", interrupt_id="pause", decision="allow",
    )
    with pytest.raises(TimeoutError):
        await hub.publish_job(job)
    await buffer.append("session:resume", {"type": "ai", "content": "started"})
    assert await hub.publish_job(job) == "resume"
    assert len(redis.stream) == 1
    assert (await buffer.read("session:resume", 0))[0][1]["content"] == "started"


@pytest.mark.parametrize("failure", ["missing", "preparation", "redis"])
async def test_resume_worker_failure_finalization_and_reclaim(failure, worker_db):
    from unittest.mock import AsyncMock

    from redis.exceptions import ConnectionError as RedisConnectionError

    runs = SimpleNamespace(
        execution_lock=MemoryRunLock(), fail_external_run=AsyncMock(),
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
    worker = AgentWorker(settings=Settings(_env_file=None), runs=runs, queue=queue, session_loader=loader, database=worker_db)
    job = ResumeJob(session_id=str(uuid4()), run_id="turn", execution_id=uuid4().hex,
                    message_id="1-0", interrupt_id="pause", decision="allow")
    await _stage(worker_db, job)
    slots = asyncio.Semaphore(0)
    await worker._execute(job, slots)
    assert slots._value == 1
    runs.execute_job.assert_not_awaited()
    runs.fail_external_run.assert_awaited_once()
    queue.ack.assert_awaited_once_with(session_id=job.session_id, message_id="1-0", execution_id=job.execution_id)
    async with worker_db.session() as db:
        assert (await db.get(ExecutionRun, job.execution_id)).status == "failed"
