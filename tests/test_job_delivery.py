"""Verify outbox row locking across PostgreSQL transactions."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from ai_coding_harness.config import Settings
from ai_coding_harness.db.dao.execution_runs import ExecutionStatus
from ai_coding_harness.db.models import AgentSession, ExecutionRun
from ai_coding_harness.server import job_delivery
from ai_coding_harness.server.distributed_runs import DistributedRunHub
from ai_coding_harness.server.run_queue import ChatJob, RedisRunQueue
from tests.memory_run_store import MemoryRunBuffer, MemoryRunLock
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.test_distributed_runs import _Redis


@pytest.fixture
async def database():
    db = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await db.prepare()
    try:
        yield db
    finally:
        await db.dispose()


async def _stage_chat(database, *, owner_status="active", payload=None):
    execution_id = uuid4().hex
    async with database.session() as db:
        owner = AgentSession(public_id=uuid4(), status=owner_status)
        db.add(owner)
        await db.flush()
        job_delivery.stage(
            db, execution_id=execution_id, session_id=owner.id,
            thread_id=str(owner.public_id), run_id=uuid4().hex,
            execution_type="chat", payload=payload if payload is not None else {"message": "hello"},
        )
    return execution_id


def _gateway(publish):
    return DistributedRunHub(
        SimpleNamespace(), queue=SimpleNamespace(publish=publish),
        buffer=MemoryRunBuffer(), lock=MemoryRunLock(),
    )


async def test_concurrent_direct_delivery_waits_and_publishes_once(database):
    execution_id = await _stage_chat(database)
    publishing = asyncio.Event()
    release = asyncio.Event()
    lock_requested = asyncio.Event()

    async def publish(job):
        publishing.set()
        await release.wait()
        return True

    @asynccontextmanager
    async def competing_session():
        async with database.session() as db:
            async def get(*args, **kwargs):
                lock_requested.set()
                return await db.get(*args, **kwargs)

            yield SimpleNamespace(get=get)

    publish_job = AsyncMock(side_effect=publish)
    gateway = _gateway(publish_job)
    async with asyncio.TaskGroup() as group:
        first = group.create_task(job_delivery.deliver(database, gateway, execution_id))
        try:
            await asyncio.wait_for(publishing.wait(), timeout=5)
            second = group.create_task(job_delivery.deliver(
                SimpleNamespace(session=competing_session), gateway, execution_id,
            ))
            await asyncio.wait_for(lock_requested.wait(), timeout=5)
            done, _ = await asyncio.wait({second}, timeout=0.1)
            assert not done
        finally:
            release.set()
    assert first.result() is second.result() is True
    publish_job.assert_awaited_once()


async def test_retry_skips_locked_row_and_delivers_next_job(database):
    locked_id = await _stage_chat(database)
    ready_id = await _stage_chat(database)
    publish = AsyncMock(return_value=True)
    gateway = _gateway(publish)

    async with database.session() as db:
        await db.get(ExecutionRun, locked_id, with_for_update=True)
        await asyncio.wait_for(job_delivery.retry_due(database, gateway), timeout=5)

    assert [call.args[0].execution_id for call in publish.await_args_list] == [ready_id]
    async with database.session() as db:
        assert await db.scalar(
            select(ExecutionRun.status).where(ExecutionRun.id == locked_id)
        ) == ExecutionStatus.QUEUING
    await job_delivery.retry_due(database, gateway)
    assert [call.args[0].execution_id for call in publish.await_args_list] == [ready_id, locked_id]


async def test_inactive_session_cancels_delivery(database):
    execution_id = await _stage_chat(database, owner_status="archived")
    publish = AsyncMock(return_value=True)
    gateway = _gateway(publish)
    assert await job_delivery.deliver(database, gateway, execution_id)
    assert await job_delivery.deliver(database, gateway, execution_id)

    publish.assert_not_awaited()
    async with database.session() as db:
        item = await db.get(ExecutionRun, execution_id)
        assert item.status == ExecutionStatus.CANCELLED
        assert item.finished_at is not None
        assert item.job_payload is item.next_attempt_at is None


@pytest.mark.parametrize("legacy_choice", [0, "plan", "other"])
async def test_old_outbox_payload_keeps_its_choice_through_redis(database, legacy_choice):
    execution_id = await _stage_chat(database, payload={
        "message": "旧请求", "clarification_id": "old-clarification", "choice": legacy_choice,
    })
    queue = RedisRunQueue(_Redis(), prefix="legacy-test:")
    gateway = DistributedRunHub(
        SimpleNamespace(), queue=queue, buffer=MemoryRunBuffer(), lock=MemoryRunLock(),
    )
    assert await job_delivery.deliver(database, gateway, execution_id)
    job = await queue.claim(consumer="worker")
    assert isinstance(job, ChatJob)
    assert (job.execution_id, job.clarification_id, job.legacy_choice) == (
        execution_id, "old-clarification", legacy_choice,
    )
