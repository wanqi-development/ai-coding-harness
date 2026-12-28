"""Read explicit session-scoped task references only when compaction is needed."""

from __future__ import annotations

import logging
from datetime import UTC
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ai_coding_harness.agent.middleware.summary_input import SummaryInputs, original_task
from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.db.dao.plans import get_plan
from ai_coding_harness.db.dao.structured_plans import list_plan_steps
from ai_coding_harness.db.dao.work_tasks import get_task_repository
from ai_coding_harness.db.models import Review, ReviewFinding
from ai_coding_harness.observability.logging import MAIN_AGENT

logger = logging.getLogger(__name__)


def _fields(row: Any, names: str) -> dict:
    return {name: getattr(row, name) for name in names.split()}


async def _load_summary_inputs(
    request, *, agent: str, database=None, session=None,
) -> SummaryInputs:
    turn = getattr(request.runtime, "context", None)
    if not isinstance(turn, TurnContext):
        turn = current_turn()
    session = turn.session if turn else session
    task = turn.task if turn else None
    raw = request.state.get("messages", request.messages)
    previous = request.state.get("_summarization_event") or {}
    original = (
        turn.request.message if turn else ""
    ) if agent == MAIN_AGENT else (previous.get("original_task") or original_task(raw))
    summary = previous.get("summary_message")
    records = []
    if task:
        records.append({
            "source": "Runtime Task Reference",
            "value": {**task.checkpoint(), "repo_dir": task.repo_dir},
        })
    plan_id = task.plan_id if task else None
    review_id = task.review_id if task else None
    if turn:
        plan_id = plan_id or turn.plan.plan_id or turn.opened_task.get("plan_id")
        records.append({
            "source": "Runtime Target Reference",
            "value": {"task_id": turn.task_id, "plan_id": plan_id},
        })
        for state in getattr(turn, "repository_pr", {}).values():
            for (repo_id, number), report_id in state.reports.items():
                target = state.review_targets.get((repo_id, number))
                if target:
                    records.append({
                        "source": "Runtime PR Review Reference",
                        "value": {"repository_id": repo_id, "pr_number": number, "review_id": report_id,
                                  "pull_request_id": target.pull_request_id, "head_sha": target.head_sha},
                    })
    if database is None or session is None:
        records.append({"source": "Persistence Snapshot", "availability": "unavailable"})
    else:
        # No writes, latest-plan guessing, execution-token access or transactions during model calls.
        async with database.session() as db:
            if task and task.task_id:
                row = await get_task_repository(
                    db, session=session, task_id=task.task_id, session_repo_id=task.session_repo_id,
                )
                records.append({
                    "source": "Persistence Snapshot", "record_type": "work_task",
                    "requested_id": task.task_id,
                    "value": {
                        **_fields(row.task, "id title status requirement_summary current_summary plan_id updated_at"),
                        **_fields(row, "branch base_ref latest_commit_sha pull_request_id"),
                    } if row else None,
                })
            if plan_id:
                plan = await get_plan(db, session_id=session.db_id, plan_id=plan_id)
                records.append({
                    "source": "Persistence Snapshot", "record_type": "plan", "requested_id": plan_id,
                    "value": _fields(plan, (
                        "id title status summary format_version replaces_plan_id updated_at"
                    )) if plan else None,
                })
                if plan:
                    stamp = plan.updated_at or plan.created_at
                    if stamp is not None:
                        if stamp.tzinfo is None:
                            stamp = stamp.replace(tzinfo=UTC)
                        records[-1]["value"]["version"] = stamp.astimezone(UTC).isoformat()
                if plan and agent != MAIN_AGENT:
                    for step in await list_plan_steps(db, plan_id):
                        record = _fields(step, (
                            "plan_id step_id goal depends_on write_scope done_criteria status content_md"
                        ))
                        if step.status != "pending":
                            record["evidence"] = {
                                key: value for key, value in (step.evidence or {}).items()
                                if key in {"summary", "checks", "artifacts", "integration", "attempts",
                                           "failure_reason", "requires_replan"}
                            }
                        records.append({
                            "source": "Persistence Snapshot", "record_type": "plan_step",
                            "value": record,
                        })
            if review_id:
                review = await db.scalar(select(Review).where(
                    Review.id == review_id, Review.session_id == session.db_id,
                ))
                records.append({
                    "source": "Persistence Snapshot", "record_type": "review",
                    "requested_id": review_id,
                    "value": _fields(review, (
                        "id plan_id pull_request_id code_revision base_sha head_sha summary status updated_at"
                    )) if review else None,
                })
                if review:
                    findings = await db.scalars(select(ReviewFinding).where(
                        ReviewFinding.review_id == review_id,
                    ).order_by(ReviewFinding.id))
                    records.extend({
                        "source": "Persistence Snapshot", "record_type": "review_finding",
                        "value": _fields(row, (
                            "id review_id severity file_path line_number title description status updated_at"
                        )),
                    } for row in findings)
    return SummaryInputs(
        original_task=original,
        previous_working_context=(
            previous.get("working_context") or (summary.text if summary is not None else "")
        ),
        records=records,
    )


async def load_summary_inputs(request, *, agent: str, database=None, session=None) -> SummaryInputs:
    """A temporarily unavailable database cannot silently erase execution history."""
    try:
        return await _load_summary_inputs(request, agent=agent, database=database, session=session)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        # Driver messages may include connection details. Keep only the failure class.
        logger.warning("Compaction persistence snapshot unavailable (%s)", type(exc).__name__)
        fallback = await _load_summary_inputs(request, agent=agent, session=session)
        fallback.records[-1]["error_type"] = type(exc).__name__
        return fallback
