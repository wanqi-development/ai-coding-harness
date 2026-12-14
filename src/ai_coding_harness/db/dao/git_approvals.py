"""Persistent one-shot Git command approvals."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import AgentSession, GitApproval

PENDING = "pending"
RESOLVED = frozenset({"approved", "denied", "terminated", "expired", "consumed"})
PLAN_DELETE_ACTION = "deletePlan"
REQUEST_PLAN_CLOSE = "request_plan_close"


def _utc(value: datetime) -> datetime:
    # SQLite drops the timezone annotation from DateTime(timezone=True).
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


SKILL_PUBLISH_ACTION = "skill_publish"
COMMAND_ENV_ACTION = "command_environment"
_SKILL_ROLES = {"qa", "planner", "coder", "reviewer", "orchestrate"}


def skill_publish_roles(choice: str | None) -> list[str] | None:
    if not isinstance(choice, str) or not choice.startswith("allow:"):
        return None
    roles = choice.removeprefix("allow:").split(",")
    if not 1 <= len(roles) <= len(_SKILL_ROLES) or not set(roles) <= _SKILL_ROLES:
        return None
    return sorted(set(roles))


def approval_choice_valid(action: str, choice: str, options) -> bool:
    if action == SKILL_PUBLISH_ACTION:
        return choice == "deny" or skill_publish_roles(choice) is not None
    return choice in {str(option.get("id")) for option in options if isinstance(option, dict)}


def approval_payload(row: GitApproval) -> dict[str, Any]:
    details = row.details if isinstance(row.details, dict) else {}
    return {
        "approval_id": row.id,
        "kind": (
            COMMAND_ENV_ACTION if row.action == COMMAND_ENV_ACTION
            else "skill_publish" if row.action == SKILL_PUBLISH_ACTION
            else "plan_delete" if row.action == PLAN_DELETE_ACTION else "git_approval"
        ),
        "request_hash": row.request_hash,
        "tool_call_id": row.tool_call_id,
        "command": row.command,
        "action": row.action,
        "risk": row.risk,
        "status": row.status,
        "choice": "provide" if row.action == COMMAND_ENV_ACTION and row.choice and row.choice.startswith("provide:") else row.choice,
        "options": row.options if isinstance(row.options, list) else [],
        "details": {key: value for key, value in details.items() if not key.startswith("_")},
        "created_at": _utc(row.created_at).isoformat(),
        "expires_at": _utc(row.expires_at).isoformat(),
        "resolved_at": _utc(row.resolved_at).isoformat() if row.resolved_at else None,
    }


async def create_or_get_approval(
    db: AsyncSession,
    *,
    session_id: int,
    request_hash: str,
    tool_call_id: str,
    command: str,
    action: str,
    risk: str,
    options: list[dict[str, Any]],
    details: dict[str, Any],
    expires_at: datetime,
) -> GitApproval:
    existing = await db.scalar(
        select(GitApproval).where(
            GitApproval.session_id == session_id,
            GitApproval.request_hash == request_hash,
        )
    )
    if existing is not None:
        return existing
    row = GitApproval(
        id=str(uuid4()),
        session_id=session_id,
        request_hash=request_hash,
        tool_call_id=tool_call_id,
        command=command,
        action=action,
        risk=risk,
        status=PENDING,
        options=options,
        details=details,
        expires_at=expires_at,
    )
    db.add(row)
    await db.flush()
    return row


async def get_approval_by_hash(
    db: AsyncSession, *, session_id: int, request_hash: str
) -> GitApproval | None:
    return await db.scalar(select(GitApproval).where(
        GitApproval.session_id == session_id,
        GitApproval.request_hash == request_hash,
    ))


async def get_approval(
    db: AsyncSession, *, session_id: int, approval_id: str, lock: bool = False,
) -> GitApproval | None:
    query = select(GitApproval).where(
        GitApproval.id == approval_id,
        GitApproval.session_id == session_id,
    )
    return await db.scalar(query.with_for_update() if lock else query)


async def pending_approval(
    db: AsyncSession, *, session_id: int
) -> GitApproval | None:
    now = datetime.now(UTC)
    row = await db.scalar(
        select(GitApproval)
        .where(
            GitApproval.session_id == session_id,
            GitApproval.status == PENDING,
        )
        .order_by(GitApproval.created_at.desc())
        .limit(1)
    )
    if row is not None and _utc(row.expires_at) <= now:
        row.status = "expired"
        row.resolved_at = now
        await db.flush()
        return None
    return row


def _unfinished_interrupt():
    return (
        GitApproval.details["_interrupt_id"].as_string().is_not(None),
        GitApproval.details["_resume_finished"].as_string().is_(None),
    )


async def resumable_approval(db: AsyncSession, *, session_id: int) -> GitApproval | None:
    return await db.scalar(
        select(GitApproval)
        .where(GitApproval.session_id == session_id, *_unfinished_interrupt())
        .order_by(
            case((GitApproval.action == PLAN_DELETE_ACTION, 0), else_=1),
            GitApproval.created_at.desc(),
            GitApproval.id,
        )
        .limit(1)
    )


def paused_git_plan_id(row: GitApproval) -> int | None:
    details = row.details
    if (
        row.action in {PLAN_DELETE_ACTION, SKILL_PUBLISH_ACTION, COMMAND_ENV_ACTION} or row.status != PENDING
        or not details.get("_interrupt_id") or details.get("_resume_finished")
    ):
        return None
    plan_id = ((details.get("_turn") or {}).get("state") or {}).get("plan_id")
    return plan_id if isinstance(plan_id, int) else None


async def abandon_plan_git_approval(
    db: AsyncSession, *, row: GitApproval,
) -> bool:
    result = await db.execute(
        update(GitApproval)
        .where(
            GitApproval.id == row.id,
            GitApproval.session_id == row.session_id,
            GitApproval.status == PENDING,
            *_unfinished_interrupt(),
        )
        .values(
            status="terminated", choice="terminate", resolved_at=datetime.now(UTC),
            details={**row.details, "_resume_finished": "yes"},
        )
    )
    return result.rowcount == 1


async def sessions_with_git_interrupts(db: AsyncSession) -> list[str]:
    ids = await db.scalars(
        select(AgentSession.public_id)
        .join(GitApproval, GitApproval.session_id == AgentSession.id)
        .where(AgentSession.status == "active", *_unfinished_interrupt())
        .distinct()
    )
    return [str(public_id) for public_id in ids]


async def resolve_approval(
    db: AsyncSession,
    *,
    session_id: int,
    approval_id: str,
    choice: str,
    run_id: str | None = None,
) -> GitApproval | None:
    row = await get_approval(db, session_id=session_id, approval_id=approval_id, lock=True)
    if row is None:
        return None
    if row.status != PENDING:
        return row
    provided = row.action == COMMAND_ENV_ACTION and choice == f"provide:{row.id}"
    if not provided and not approval_choice_valid(row.action, choice, row.options):
        raise ValueError(f"无效审批选项：{choice}")
    if row.action == COMMAND_ENV_ACTION and run_id:
        row.details = {**row.details, "_credential_run_id": row.details.get("_credential_run_id") or run_id}
    if not provided and _utc(row.expires_at) <= datetime.now(UTC):
        row.status = "expired"
    else:
        row.choice = choice
        row.status = {
            "allow": "approved",
            "deny": "denied",
            "terminate": "terminated",
        }["allow" if provided or (row.action == SKILL_PUBLISH_ACTION and choice.startswith("allow:")) else choice]
    row.resolved_at = datetime.now(UTC)
    await db.flush()
    return row


async def consume_approval(
    db: AsyncSession,
    *,
    session_id: int,
    approval_id: str,
) -> bool:
    result = await db.execute(
        update(GitApproval)
        .where(
            GitApproval.id == approval_id,
            GitApproval.session_id == session_id,
            GitApproval.status == "approved",
            or_(GitApproval.action == COMMAND_ENV_ACTION, GitApproval.expires_at > datetime.now(UTC)),
        )
        .values(status="consumed")
        .execution_options(synchronize_session="fetch")
    )
    return result.rowcount == 1


async def expire_approval(
    db: AsyncSession,
    *,
    session_id: int,
    approval_id: str,
) -> bool:
    row = await get_approval(db, session_id=session_id, approval_id=approval_id)
    if row is None or row.status != PENDING:
        return False
    row.status = "expired"
    row.resolved_at = datetime.now(UTC)
    await db.flush()
    return True


__all__ = [
    "PENDING",
    "RESOLVED",
    "approval_payload",
    "consume_approval",
    "create_or_get_approval",
    "expire_approval",
    "get_approval",
    "pending_approval",
    "resolve_approval",
]
