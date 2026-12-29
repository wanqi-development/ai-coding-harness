"""PostgreSQL checks for durable interrupt state and the additive migration."""

import asyncio
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from ai_coding_harness.config import Settings
from ai_coding_harness.core.interrupts import (
    InterruptConflict,
    InterruptExpired,
    InterruptKind,
    InterruptStatus,
)
from ai_coding_harness.db.dao import interrupts
from ai_coding_harness.db.models import AgentSession, ExecutionRun, TurnInterrupt
from ai_coding_harness.server import job_delivery
from ai_coding_harness.server.run_queue import ResumeJob
from tests.interrupt_helpers import submit_choice
from tests.postgres_database import PostgresTestDatabase, postgres_url


@pytest.fixture
async def interrupt_db():
    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    try:
        async with database.session() as db:
            session = AgentSession(public_id=uuid4())
            db.add(session)
            await db.flush()
        yield database, session.id
    finally:
        await database.dispose()


async def _create(db, session_id, *, execution_id="execution-1", run_id="logical-run", expires_at=None):
    return await interrupts.create_or_get_interrupt(
        db, session_id=session_id, run_id=run_id, execution_id=execution_id,
        kind=InterruptKind.GIT_APPROVAL, thread_id="thread", request_hash="a" * 64,
        payload={"options": [{"id": "allow"}, {"id": "deny"}]},
        expires_at=expires_at or datetime.now(UTC) + timedelta(minutes=5),
    )


async def test_rebind_pending_updates_progress_only(interrupt_db):
    database, session_id = interrupt_db
    target = {"session_id": session_id, "task_id": 5, "session_repo_id": 7, "source_sha": "a" * 40}
    original = {"state": {"task_context": target, "opened_task_id": 5}, "text": "first"}
    async with database.session() as db:
        row = await _create(db, session_id)
        key = {"session_id": session_id, "interrupt_id": row.id, "graph_interrupt_id": "graph"}
        await interrupts.bind_checkpoint(db, **key, continuation=original)
        identity = row.expires_at, row.payload, row.request_hash
    async with database.session() as db:
        assert await interrupts.bind_checkpoint(db, **{**key, "session_id": session_id + 1}, continuation={}) is None
        assert await interrupts.bind_checkpoint(db, **{**key, "interrupt_id": "unknown"}, continuation={}) is None
        with pytest.raises(InterruptConflict):
            await interrupts.bind_checkpoint(db, **{**key, "graph_interrupt_id": "other"}, continuation=original)
        for change in ({"session_repo_id": 8}, {"source_sha": "b" * 40}, {"task_id": 4}):
            with pytest.raises(InterruptConflict):
                await interrupts.bind_checkpoint(db, **key, continuation={
                    "state": {**original["state"], "task_context": {**target, **change}},
                })
        updated = await interrupts.bind_checkpoint(
            db, **key, continuation={"state": {"task_context": None, "opened_task_id": 5}, "text": "second"},
        )
        expected = {**original, "text": "second"}
        assert updated.continuation == expected
        assert (updated.expires_at, updated.payload, updated.request_hash) == identity
        writes = []
        sa.event.listen(db.sync_session, "before_flush", lambda *_: writes.append(True))
        await interrupts.bind_checkpoint(db, **key, continuation=expected)
        assert not writes and not db.dirty


@pytest.mark.parametrize("status", [status for status in InterruptStatus if status != InterruptStatus.PENDING])
async def test_rebind_rejects_processed_even_with_same_snapshot(interrupt_db, status):
    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id)
        key = {"session_id": session_id, "interrupt_id": row.id, "graph_interrupt_id": "graph"}
        await interrupts.bind_checkpoint(db, **key, continuation={})
        row.status = status
        await db.flush()
        for snapshot in ({}, {"text": "new"}):
            with pytest.raises(InterruptConflict):
                await interrupts.bind_checkpoint(db, **key, continuation=snapshot)


async def test_interrupt_lifecycle_and_execution_ids(interrupt_db):
    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id)
        key = {"session_id": session_id, "interrupt_id": row.id}
        assert await interrupts.list_open_interrupts(db, session_id=session_id) == []
        assert await interrupts.submit_response(
            db, **key, resume_execution_id="execution-2", response={"decision": "allow"},
        ) is None
        await interrupts.bind_checkpoint(
            db, **key, graph_interrupt_id="checkpoint-interrupt", continuation={"intent": "coding"},
        )
        assert await interrupts.list_open_interrupts(db, session_id=session_id) == [row]
        assert await interrupts.get_interrupt(db, session_id=session_id + 1, interrupt_id=row.id) is None

    async with database.session() as db:
        assert await interrupts.submit_response(
            db, **key, resume_execution_id="execution-1", response={"decision": "allow"},
        ) is None
        submitted = await interrupts.submit_response(
            db, **key, resume_execution_id="execution-2", response={"decision": "allow"},
        )
        duplicate = await interrupts.submit_response(
            db, **key, resume_execution_id="execution-3", response={"decision": "allow"},
        )
        assert submitted == "execution-2" and duplicate is None
        submitted = await interrupts.get_interrupt(db, **key)
        assert (submitted.run_id, submitted.execution_id, submitted.resume_execution_id) == (
            "logical-run", "execution-1", "execution-2",
        )
        assert submitted.status == InterruptStatus.SUBMITTED
        assert submitted.submitted_at is not None
        assert await interrupts.submit_response(
            db, **key, resume_execution_id="other", response={"decision": "deny"},
        ) is None

    async with database.session() as db:
        assert await interrupts.claim_resume(db, **key, execution_id="other") is None
        claimed = await interrupts.claim_resume(db, **key, execution_id="execution-2")
        assert claimed.status == InterruptStatus.RESUMING
        assert await interrupts.claim_resume(db, **key, execution_id="execution-2") is None
        completed = await interrupts.finish_resume(
            db, **key, execution_id="execution-2", outcome=InterruptStatus.COMPLETED,
        )
        assert completed.completed_at is not None
        assert await interrupts.list_open_interrupts(db, session_id=session_id) == []


async def test_concurrent_create_and_submit_are_idempotent(interrupt_db):
    database, session_id = interrupt_db

    async def create():
        async with database.session() as db:
            return (await _create(db, session_id)).id

    first, second = await asyncio.gather(create(), create())
    assert first == second
    key = {"session_id": session_id, "interrupt_id": first}
    async with database.session() as db:
        other_run = await _create(db, session_id, run_id="new-logical-run")
        assert other_run.id != first
        replay = await _create(db, session_id, execution_id="execution-2")
        assert replay.id == first and replay.execution_id == "execution-1"
        await interrupts.bind_checkpoint(db, **key, graph_interrupt_id="graph-id", continuation={})

    async def submit(execution_id, decision):
        async with database.session() as db:
            return await interrupts.submit_response(
                db, **key, resume_execution_id=execution_id, response={"decision": decision},
            )

    outcomes = await asyncio.gather(submit("execution-a", "allow"), submit("execution-b", "deny"))
    assert outcomes.count(None) == 1


async def test_expired_interrupt_can_be_resumed_with_timeout_result(interrupt_db):
    database, session_id = interrupt_db
    now = datetime.now(UTC)
    async with database.session() as db:
        row = await _create(db, session_id, expires_at=now - timedelta(seconds=1))
        key = {"session_id": session_id, "interrupt_id": row.id}
        assert await interrupts.list_due_interrupts(db, now=now) == []
        await interrupts.bind_checkpoint(db, **key, graph_interrupt_id="graph-id", continuation={})
        assert await interrupts.list_due_interrupts(db, now=now) == [row]
        with pytest.raises(InterruptExpired):
            await submit_choice(db, row, "allow")
        await interrupts.submit_response(
            db, **key, resume_execution_id="timer", response={"decision": "expired"}, on_expiry=True,
        )
        assert await interrupts.list_due_interrupts(db, now=now) == []
        assert await interrupts.claim_resume(db, **key, execution_id="timer") is row
        await interrupts.finish_resume(db, **key, execution_id="timer", outcome=InterruptStatus.EXPIRED)
        assert row.status == InterruptStatus.EXPIRED


def test_interrupt_migration_keeps_legacy_approvals():
    migration = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "alembic/versions/b60ad79e2f31_add_interrupts.py"
    ))
    consumption = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "alembic/versions/c58a3d1649bf_interrupt_consumption.py"
    ))
    execution_lookup = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "alembic/versions/f4c17d0e859b_interrupt_execution_lookup.py"
    ))
    outbox = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "alembic/versions/da921bf4ae65_interrupt_deliveries.py"
    ))
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            db.exec_driver_sql("CREATE TABLE sessions(id bigint PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE git_approvals(id text PRIMARY KEY)")
            db.exec_driver_sql("INSERT INTO git_approvals VALUES ('legacy')")
            migration["upgrade"]()
            consumption["upgrade"]()
            execution_lookup["upgrade"]()
            outbox["upgrade"]()
            assert {col["name"] for col in sa.inspect(db).get_columns("interrupt_deliveries")} == {
                "execution_id", "session_id", "interrupt_id", "run_id", "decision", "attempts", "next_attempt_at",
            }
            table = TurnInterrupt.__table__
            assert {col["name"] for col in sa.inspect(db).get_columns(table.name)} == set(table.columns.keys())
            assert {idx["name"] for idx in sa.inspect(db).get_indexes(table.name) if not idx.get("duplicates_constraint")} == {
                index.name for index in table.indexes
            }
            assert db.exec_driver_sql("SELECT id FROM git_approvals").scalar_one() == "legacy"
            outbox["downgrade"]()
            assert not sa.inspect(db).has_table("interrupt_deliveries")
            execution_lookup["downgrade"]()
            consumption["downgrade"]()
            migration["downgrade"]()
            assert not sa.inspect(db).has_table(table.name)
            assert db.exec_driver_sql("SELECT id FROM git_approvals").scalar_one() == "legacy"
    finally:
        engine.dispose()



async def test_delivery_retries_across_gateways_without_changing_execution(interrupt_db):
    from unittest.mock import AsyncMock

    from ai_coding_harness.server.interrupts import delivery

    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id)
        row.payload = {"options": [{"id": "allow"}, {"id": "deny"}], "action": "", "details": {}}
        await db.flush()
        await interrupts.bind_checkpoint(
            db, session_id=session_id, interrupt_id=row.id, graph_interrupt_id="pause", continuation={},
        )
        execution_id = await submit_choice(db, row, "allow")
        assert await submit_choice(db, row, "allow") == execution_id
        with pytest.raises(InterruptConflict):
            await submit_choice(db, row, "deny")

    offline = AsyncMock()
    offline.publish_job.side_effect = ConnectionError("Redis offline")
    assert not await job_delivery.deliver(database, offline, execution_id)
    async with database.session() as db:
        item = await db.get(ExecutionRun, execution_id)
        owner = await db.get(AgentSession, session_id)
        assert item.delivery_attempts == 1
        item.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        assert (await db.get(TurnInterrupt, row.id)).status == "submitted"
    gateway = AsyncMock()
    gateway.has_run.return_value = False
    await asyncio.gather(delivery.sweep(database, gateway), delivery.sweep(database, gateway))
    job = ResumeJob(
        session_id=str(owner.public_id), actor_id=owner.user_id, run_id=row.run_id,
        execution_id=execution_id, interrupt_id=row.id, decision="allow",
    )
    offline.publish_job.assert_awaited_once_with(job)
    gateway.publish_job.assert_awaited_once_with(job)
    async with database.session() as db:
        saved = await db.get(ExecutionRun, execution_id)
        assert (saved.status, saved.job_payload) == ("queued", None)


async def test_expiry_without_an_http_request_and_worker_preparation_failure(interrupt_db):
    from unittest.mock import AsyncMock

    from ai_coding_harness.db.dao.execution_runs import ExecutionStatus
    from ai_coding_harness.server import execution_lifecycle
    from ai_coding_harness.server.interrupts import delivery

    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id, expires_at=datetime.now(UTC) - timedelta(seconds=1))
        row.payload = {"action": "", "details": {}, "options": []}
        await db.flush()
        await interrupts.bind_checkpoint(
            db, session_id=session_id, interrupt_id=row.id, graph_interrupt_id="pause", continuation={},
        )
    gateway = AsyncMock()
    gateway.has_run.return_value = False
    await delivery.sweep(database, gateway)
    await delivery.sweep(database, gateway)
    gateway.publish_job.assert_awaited_once()
    job = gateway.publish_job.await_args.args[0]
    assert isinstance(job, ResumeJob)
    execution_id = job.execution_id
    async with database.session() as db:
        assert not await execution_lifecycle.finish(db, session_id, "different-execution", ExecutionStatus.FAILED)
        saved = await db.get(TurnInterrupt, row.id)
        assert saved.status == "submitted" and saved.response == {"decision": "expired"}
        (await db.get(ExecutionRun, execution_id)).status = "running"
    async with database.session() as db:
        assert await execution_lifecycle.finish(db, session_id, execution_id, ExecutionStatus.FAILED)
    async with database.session() as db:
        assert (await db.get(TurnInterrupt, row.id)).status == "failed"
        assert await interrupts.list_open_interrupts(db, session_id=session_id) == []


async def test_terminal_execution_repairs_unfinished_interrupt_without_reexecution(interrupt_db):
    from unittest.mock import AsyncMock

    from ai_coding_harness.server.interrupts import delivery

    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id)
        row.payload = {"options": [{"id": "allow"}, {"id": "deny"}], "action": "", "details": {}}
        await db.flush()
        await interrupts.bind_checkpoint(
            db, session_id=session_id, interrupt_id=row.id, graph_interrupt_id="pause", continuation={},
        )
        execution_id = await submit_choice(db, row, "allow")
    gateway = AsyncMock()
    gateway.has_run.return_value = False
    assert await job_delivery.deliver(database, gateway, execution_id)
    gateway.publish_job.reset_mock()
    async with database.session() as db:
        (await db.get(ExecutionRun, execution_id)).status = "failed"
    await delivery.sweep(database, gateway)
    await delivery.sweep(database, gateway)
    gateway.publish_job.assert_not_awaited()
    async with database.session() as db:
        assert (await db.get(TurnInterrupt, row.id)).status == "failed"
        assert await interrupts.list_open_interrupts(db, session_id=session_id) == []


async def test_outbox_rolls_back_with_response(interrupt_db):

    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id)
        row.payload = {"options": [{"id": "allow"}, {"id": "deny"}], "action": "", "details": {}}
        await db.flush()
        await interrupts.bind_checkpoint(
            db, session_id=session_id, interrupt_id=row.id, graph_interrupt_id="pause", continuation={},
        )
    with pytest.raises(RuntimeError):
        async with database.session() as db:
            saved = await interrupts.get_interrupt(db, session_id=session_id, interrupt_id=row.id, lock=True)
            execution_id = await submit_choice(db, saved, "allow")
            raise RuntimeError("transaction failed")
    async with database.session() as db:
        assert (await db.get(TurnInterrupt, row.id)).status == "pending"
        assert await db.get(ExecutionRun, execution_id) is None


@pytest.mark.parametrize("choice", ["request_plan_close", "terminate"])
async def test_git_approval_rejects_removed_choices(interrupt_db, choice):
    from ai_coding_harness.server.interrupts import service

    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id)
        row.payload = {
            "options": [{"id": "allow"}, {"id": "deny"}, {"id": choice}],
            "action": "reset", "command": "git reset", "risk": "discard_worktree", "details": {},
        }
        await db.flush()
        await interrupts.bind_checkpoint(
            db, session_id=session_id, interrupt_id=row.id, graph_interrupt_id="pause",
            continuation={"state": {"plan_id": 79}},
        )
        assert service.public_payload(row)["options"] == [{"id": "allow"}, {"id": "deny"}]
        with pytest.raises(ValueError, match="无效中断选项"):
            await submit_choice(db, row, choice)
        assert row.status == "pending" and row.response is None and row.resume_execution_id is None
        assert await db.scalar(sa.select(ExecutionRun).where(ExecutionRun.session_id == row.session_id)) is None


def test_remove_legacy_approval_table_migration():
    migration = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "alembic/versions/e307c8a9156b_remove_legacy_git_approvals.py"
    ))
    assert "git_approvals" not in TurnInterrupt.metadata.tables
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            db.exec_driver_sql("CREATE TABLE sessions(id bigint PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE git_approvals(id text PRIMARY KEY)")
            migration["upgrade"]()
            assert not sa.inspect(db).has_table("git_approvals")
            migration["downgrade"]()
            assert sa.inspect(db).has_table("git_approvals")
            assert next(
                col for col in sa.inspect(db).get_columns("git_approvals") if col["name"] == "choice"
            )["type"].length == 96
            migration["upgrade"]()
            assert not sa.inspect(db).has_table("git_approvals")
    finally:
        engine.dispose()


async def test_credential_storage_only_after_winning_update(interrupt_db, caplog):
    from unittest.mock import AsyncMock

    from ai_coding_harness.core.interrupts import CredentialStorageUnavailable, InterruptNotFound
    from ai_coding_harness.server.interrupts import delivery
    from ai_coding_harness.server.interrupts.handlers import HANDLERS
    from ai_coding_harness.server.interrupts.schema import (
        CredentialSubmission,
        InterruptChoice,
        SubmissionContext,
    )

    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id)
        row.kind = InterruptKind.COMMAND_ENVIRONMENT
        row.payload = {"details": {"_user_id": 1, "missing_env": ["TOKEN"]}}
        await db.flush()
        key = {"session_id": session_id, "interrupt_id": row.id}
        await interrupts.bind_checkpoint(db, **key, graph_interrupt_id="pause", continuation={})
        handler = HANDLERS[row.kind]
        cancel = InterruptChoice(choice="deny")
        with pytest.raises(InterruptNotFound):
            await handler.prepare(row, cancel, SubmissionContext(db, 2))
        assert (await handler.prepare(row, cancel, SubmissionContext(db, 1))).on_accepted is None

    store = AsyncMock()
    body = CredentialSubmission(mode="command", values={"TOKEN": "fictional-value"})

    async def submit(submission):
        async with database.session() as db:
            current = await interrupts.get_interrupt(db, **key)
            decision = await handler.prepare(current, submission, SubmissionContext(db, 1, store))
            return await delivery.submit(db, current, decision)

    with pytest.raises(InterruptConflict):
        await submit(body.model_copy(update={"mode": "task"}))
    store.submit.assert_not_awaited()
    store.submit.side_effect = ConnectionError("fictional-value")
    with pytest.raises(CredentialStorageUnavailable):
        await submit(body)
    assert "fictional-value" not in caplog.text
    async with database.session() as db:
        saved = await interrupts.get_interrupt(db, **key)
        assert saved.status == "pending" and saved.resume_execution_id is None
        assert await db.scalar(sa.select(ExecutionRun)) is None

    store.submit.reset_mock(side_effect=True)
    first, second = await asyncio.gather(submit(body), submit(body))
    assert first == second
    store.submit.assert_awaited_once()
    with pytest.raises(InterruptConflict):
        await submit(cancel)
    async with database.session() as db:
        saved = await interrupts.get_interrupt(db, **key)
        assert saved.response == {"decision": "provide", "credential_ref": saved.id}
        assert (await db.get(ExecutionRun, first)).job_payload["decision"] == f"provide:{saved.id}"


async def test_skill_choices_are_canonical_and_worker_requires_submission(interrupt_db):
    from ai_coding_harness.server.interrupts import service

    database, session_id = interrupt_db
    async with database.session() as db:
        row = await _create(db, session_id)
        row.kind = InterruptKind.SKILL_PUBLISH
        row.payload = {**row.payload, "details": {"roles": ["coder", "planner"]}}
        await db.flush()
        await interrupts.bind_checkpoint(
            db, session_id=session_id, interrupt_id=row.id, graph_interrupt_id="pause", continuation={},
        )
        with pytest.raises(InterruptConflict):
            await service.begin_resume(db, row=row, choice="deny")
        for invalid in ("allow", "allow:unknown", "allow:qa"):
            with pytest.raises(ValueError):
                await submit_choice(db, row, invalid)
        assert row.status == "pending"
        first = await submit_choice(db, row, "allow:planner,coder,coder")
        assert await submit_choice(db, row, "allow:coder,planner") == first
        assert row.response == {"decision": "allow:coder,planner", "roles": ["coder", "planner"]}
        with pytest.raises(InterruptConflict):
            await submit_choice(db, row, "deny")
        with pytest.raises(InterruptConflict):
            await service.begin_resume(db, row=row, choice="deny")
        assert row.status == "submitted"
