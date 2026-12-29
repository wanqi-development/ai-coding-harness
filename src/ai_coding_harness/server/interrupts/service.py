"""Create, publish and resolve durable interrupts from tools and turn runners."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.core.interrupts import InterruptConflict, InterruptKind, InterruptStatus
from ai_coding_harness.db.dao import interrupts as dao
from ai_coding_harness.db.models import TurnInterrupt
from ai_coding_harness.server.output_run_context import current_execution_id, current_logical_run
from ai_coding_harness.tools.context import get_configurable

from .handlers import git_options

_NEW_TO_WIRE = {InterruptKind.PLAN_CLOSE: "plan_delete"}
_resume_execution: ContextVar[str | None] = ContextVar("interrupt_resume_execution", default=None)


def wire_kind(kind: str) -> str:
    return _NEW_TO_WIRE.get(kind, kind)


def execution_scope(thread_id: str) -> tuple[str, str]:
    execution_id = current_execution_id.get() or _resume_execution.get() or get_configurable("execution_id")
    run_id = current_logical_run.get() or get_configurable("run_id") or execution_id
    # Standalone graphs have a checkpoint thread but no output transport.
    run_id = run_id or uuid5(NAMESPACE_URL, thread_id).hex
    return run_id, execution_id or uuid5(NAMESPACE_URL, f"execution:{run_id}").hex


@contextmanager
def resume_context(row: TurnInterrupt):
    token = current_logical_run.set(row.run_id)
    execution_token = _resume_execution.set(row.resume_execution_id)
    try:
        yield
    finally:
        _resume_execution.reset(execution_token)
        current_logical_run.reset(token)


async def find_request(
    db: AsyncSession, *, session_id: int, kind: InterruptKind, request_hash: str, thread_id: str,
) -> TurnInterrupt | None:
    run_id, _ = execution_scope(thread_id)
    return await dao.find_interrupt(db, session_id=session_id, run_id=run_id, kind=kind, request_hash=request_hash)


async def create_request(
    db: AsyncSession, *, session_id: int, kind: InterruptKind, request_hash: str, thread_id: str,
    tool_call_id: str | None, details: dict, options: list[dict], expires_at: datetime,
    command: str = "", action: str = "", risk: str = "",
) -> TurnInterrupt:
    run_id, execution_id = execution_scope(thread_id)
    return await dao.create_or_get_interrupt(
        db, session_id=session_id, run_id=run_id, execution_id=execution_id, kind=kind,
        thread_id=thread_id, request_hash=request_hash, tool_call_id=tool_call_id, expires_at=expires_at,
        payload={"command": command, "action": action, "risk": risk, "options": options, "details": details},
    )


async def get_request(
    db: AsyncSession, *, session_id: int, interrupt_id: str, lock: bool = False,
) -> TurnInterrupt | None:
    return await dao.get_interrupt(db, session_id=session_id, interrupt_id=interrupt_id, lock=lock)


def details_for(row: TurnInterrupt) -> dict:
    return row.payload["details"]


def decision_for(row: TurnInterrupt) -> str | None:
    return (row.response or {}).get("decision")


def response_consumed(row: TurnInterrupt) -> bool:
    return row.consumed_at is not None


def public_payload(row: TurnInterrupt) -> dict:
    options = row.payload["options"]
    return {
        **{key: row.payload[key] for key in ("command", "action", "risk")},
        "options": git_options(options) if row.kind == InterruptKind.GIT_APPROVAL else options,
        "logical_run_id": row.run_id,
        "execution_id": row.execution_id,
        "resume_execution_id": row.resume_execution_id,
        "approval_id": row.id,
        "kind": wire_kind(row.kind),
        "request_hash": row.request_hash,
        "tool_call_id": row.tool_call_id or "",
        "status": row.status,
        "choice": decision_for(row),
        "details": {key: value for key, value in details_for(row).items() if not key.startswith("_")},
        "created_at": row.created_at.isoformat(),
        "expires_at": row.expires_at.isoformat(),
        "resolved_at": row.submitted_at.isoformat() if row.submitted_at else None,
    }


def graph_payload(row: TurnInterrupt) -> dict:
    return {"kind": wire_kind(row.kind), "approval_id": row.id}


async def bind_pause(
    db: AsyncSession, *, row: TurnInterrupt, graph_interrupt_id: str,
    thread_id: str, continuation: dict[str, Any],
) -> None:
    if row.graph_interrupt_id is None:
        row.thread_id = thread_id
    elif row.thread_id != thread_id:
        raise InterruptConflict("审批对应的图线程已变化")
    await dao.bind_checkpoint(
        db, session_id=row.session_id, interrupt_id=row.id, graph_interrupt_id=graph_interrupt_id,
        continuation=continuation,
    )


async def pending_request(db: AsyncSession, *, session_id: int) -> TurnInterrupt | None:
    rows = await dao.list_open_interrupts(db, session_id=session_id)
    return rows[-1] if rows else None


def public_action(row: TurnInterrupt) -> str:
    return row.payload["action"]


async def finish_request(db: AsyncSession, *, row: TurnInterrupt, failed: bool = False) -> None:
    if row.status == InterruptStatus.RESUMING:
        outcomes = {"expired": InterruptStatus.EXPIRED}
        outcome = InterruptStatus.FAILED if failed else outcomes.get(decision_for(row), InterruptStatus.COMPLETED)
        await dao.finish_resume(
            db, session_id=row.session_id, interrupt_id=row.id, execution_id=row.resume_execution_id, outcome=outcome,
        )
    elif failed and row.status in (InterruptStatus.PENDING, InterruptStatus.SUBMITTED):
        row.status = InterruptStatus.FAILED
        row.completed_at = datetime.now(UTC)


def matches_resume(row: TurnInterrupt, choice: str) -> bool:
    if row.status not in (InterruptStatus.SUBMITTED, InterruptStatus.RESUMING) or not row.response:
        return False
    execution_id = current_execution_id.get() or _resume_execution.get() or row.resume_execution_id
    if not execution_id or row.resume_execution_id != execution_id:
        return False
    reference = row.response.get("credential_ref")
    expected = f"provide:{reference}" if reference else decision_for(row)
    return choice == expected


async def begin_resume(db: AsyncSession, *, row: TurnInterrupt, choice: str) -> dict | None:
    """Workers can only claim a decision already accepted by the gateway."""
    if row.completed_at is not None:
        return None
    if not matches_resume(row, choice):
        raise InterruptConflict("中断未提交或恢复请求与已提交结果不匹配")
    execution_id = row.resume_execution_id
    response = row.response
    if row.status == InterruptStatus.SUBMITTED:
        await dao.claim_resume(db, session_id=row.session_id, interrupt_id=row.id, execution_id=execution_id)
    if row.status != InterruptStatus.RESUMING or row.resume_execution_id != execution_id:
        raise InterruptConflict("中断已由其他执行恢复")
    return {"approval_id": row.id, "choice": response["decision"],
            **({"credential_ref": response["credential_ref"]} if "credential_ref" in response else {})}


async def consume_git_approval(
    db: AsyncSession, *, session_id: int, approval_id: str, thread_id: str, tool_call_id: str,
    command: str, risk: str, fingerprint: str,
) -> bool:
    """A later credential interrupt replays the Git decision within the same command."""
    if not tool_call_id or not thread_id or not fingerprint:
        return False
    run_id, _ = execution_scope(thread_id)
    row = await dao.lock_git_approval(
        db, session_id=session_id, interrupt_id=approval_id, run_id=run_id, tool_call_id=tool_call_id,
    )
    if row is None or decision_for(row) != "allow":
        return False
    # Handoff binds the outer graph thread on the row. The approval records the issuing thread.
    details = details_for(row)
    if (row.payload.get("action") == "recoverTaskBranch" or row.payload.get("command") != command
            or row.payload.get("risk") != risk or details.get("thread_id") != thread_id
            or details.get("fingerprint") != fingerprint):
        return False
    if response_consumed(row):
        return row.status in (InterruptStatus.RESUMING, InterruptStatus.COMPLETED) and row.expires_at > datetime.now(UTC)
    return await consume_decision(db, row=row, decision="allow")


async def consume_decision(db: AsyncSession, *, row: TurnInterrupt, decision: str) -> bool:
    return await dao.consume_response(
        db, session_id=row.session_id, interrupt_id=row.id, decision=decision,
        check_expiry=row.kind != InterruptKind.COMMAND_ENVIRONMENT,
    )
