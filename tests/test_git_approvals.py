"""Persistent Git command approval lifecycle."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ai_coding_harness.core.interrupts import InterruptKind, InterruptStatus
from ai_coding_harness.db import Base
from ai_coding_harness.db.models import AgentSession
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.output_run_context import current_logical_run
from tests.interrupt_helpers import submit_choice
from tests.postgres_database import postgres_url


@asynccontextmanager
async def _database(tmp_path: Path):
    engine = create_async_engine(postgres_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    class _Db:
        @asynccontextmanager
        async def session(self):
            async with factory() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

    db = _Db()
    async with db.session() as session:
        row = AgentSession(public_id=uuid.uuid4())
        session.add(row)
        await session.flush()
        session_id = row.id
    try:
        yield db, session_id
    finally:
        await engine.dispose()


OPTIONS = [
    {"id": "deny", "label": "拒绝", "description": "", "tone": "safe"},
    {"id": "allow", "label": "允许", "description": "", "tone": "danger"},
]


@pytest.mark.asyncio
async def test_shared_consumer_is_one_shot_and_resolution_is_persisted(
    tmp_path: Path,
) -> None:
    async with _database(tmp_path) as (db, session_id), db.session() as session:
        row = await interrupts.create_request(
            session,
            session_id=session_id, kind=InterruptKind.GIT_APPROVAL, thread_id="thread",
            request_hash="a" * 64,
            tool_call_id="call-1",
            command="git reset --hard",
            action="reset",
            risk="discard_worktree",
            options=OPTIONS,
            details={"branch": "feature/x", "head_sha": "b" * 40},
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        same = await interrupts.create_request(
            session,
            session_id=session_id, kind=InterruptKind.GIT_APPROVAL, thread_id="thread",
            request_hash="a" * 64,
            tool_call_id="ignored",
            command="ignored",
            action="",
            risk="",
            options=OPTIONS,
            details={},
            expires_at=datetime.now(UTC),
        )
        assert same.id == row.id

        assert interrupts.graph_payload(row) == {"kind": "git_approval", "approval_id": row.id}
        await interrupts.bind_pause(session, row=row, graph_interrupt_id="graph", thread_id="thread", continuation={})
        await submit_choice(session, row, "allow")
        resolved = await interrupts.begin_resume(session, row=row, choice="allow")
        assert resolved == {"approval_id": row.id, "choice": "allow"}
        assert await interrupts.consume_decision(session, row=row, decision="allow")
        assert not await interrupts.consume_decision(session, row=row, decision="allow")
        await interrupts.finish_request(session, row=row)
        assert await interrupts.pending_request(session, session_id=session_id) is None


async def test_git_replay_requires_the_same_allowed_command_and_live_approval(tmp_path):
    async with _database(tmp_path) as (db, session_id), db.session() as session:
        command = {
            "session_id": session_id, "thread_id": "inner", "tool_call_id": "call",
            "command": "git clean -fd", "risk": "delete_untracked",
        }
        row = await interrupts.create_request(
            session, **command, kind=InterruptKind.GIT_APPROVAL, request_hash="e" * 64,
            action="clean", options=OPTIONS, details={"thread_id": "inner", "fingerprint": "original"},
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        await interrupts.bind_pause(session, row=row, graph_interrupt_id="pause", thread_id="outer", continuation={})
        args = {**command, "approval_id": row.id, "fingerprint": "original"}
        assert not await interrupts.consume_git_approval(session, **args)
        await submit_choice(session, row, "allow")
        assert not await interrupts.consume_git_approval(session, **args)
        await interrupts.begin_resume(session, row=row, choice="allow")
        assert await interrupts.consume_git_approval(session, **args)
        await session.refresh(row)
        consumed_at = row.consumed_at
        assert consumed_at and await interrupts.consume_git_approval(session, **args)
        await interrupts.finish_request(session, row=row)
        assert await interrupts.consume_git_approval(session, **args)
        assert row.consumed_at == consumed_at
        for change in (
            {"session_id": session_id + 1}, {"approval_id": "other"}, {"tool_call_id": "another"},
            {"command": "git clean -fdx"}, {"risk": "different"}, {"fingerprint": "changed"},
            {"thread_id": "outer"},
        ):
            assert not await interrupts.consume_git_approval(session, **{**args, **change})
        token = current_logical_run.set("other-run")
        try:
            assert not await interrupts.consume_git_approval(session, **args)
        finally:
            current_logical_run.reset(token)
        row.status = InterruptStatus.FAILED
        assert not await interrupts.consume_git_approval(session, **args)
        row.status = InterruptStatus.COMPLETED
        row.response = {"decision": "deny"}
        assert not await interrupts.consume_git_approval(session, **args)
        row.response = {"decision": "allow"}
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        assert not await interrupts.consume_git_approval(session, **args)
        assert row.consumed_at == consumed_at


@pytest.mark.asyncio
async def test_invalid_approval_choice_does_not_change_pending_state(
    tmp_path: Path,
) -> None:
    async with _database(tmp_path) as (db, session_id), db.session() as session:
        row = await interrupts.create_request(
            session,
            session_id=session_id, kind=InterruptKind.GIT_APPROVAL, thread_id="thread",
            request_hash="c" * 64,
            tool_call_id="call-2",
            command="git clean -fd",
            action="clean",
            risk="delete_untracked",
            options=OPTIONS,
            details={},
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        await interrupts.bind_pause(session, row=row, graph_interrupt_id="graph", thread_id="thread", continuation={})
        with pytest.raises(ValueError):
            await submit_choice(session, row, "something-else")
        pending = await interrupts.pending_request(session, session_id=session_id)
        assert pending is not None
        assert pending.status == "pending"


@pytest.mark.asyncio
async def test_restart_only_finds_unfinished_checkpoint_approvals(tmp_path: Path) -> None:
    async with _database(tmp_path) as (db, session_id):
        async with db.session() as session:
            row = await interrupts.create_request(
                session, session_id=session_id, kind=InterruptKind.GIT_APPROVAL, thread_id="thread", request_hash="d" * 64,
                tool_call_id="call-3", command="git reset --hard",
                action="reset", risk="discard_worktree", options=OPTIONS, details={},
                expires_at=datetime.now(UTC) + timedelta(minutes=10),
            )
            approval_id = row.id
            assert await interrupts.pending_request(session, session_id=session_id) is None
            await interrupts.bind_pause(
                session, row=row, graph_interrupt_id="persisted-checkpoint", thread_id="thread", continuation={},
            )
        async with db.session() as session:
            pending = await interrupts.pending_request(session, session_id=session_id)
            assert pending.graph_interrupt_id == "persisted-checkpoint"
            assert datetime.fromisoformat(interrupts.public_payload(pending)["expires_at"]).tzinfo is UTC
            await submit_choice(session, pending, "allow")
            await interrupts.begin_resume(session, row=pending, choice="allow")
        async with db.session() as session:
            row = await interrupts.pending_request(session, session_id=session_id)
            assert row.id == approval_id and row.status == "resuming"
            assert await interrupts.consume_decision(session, row=row, decision="allow")
            await interrupts.finish_request(session, row=row)
        async with db.session() as session:
            assert await interrupts.pending_request(session, session_id=session_id) is None
