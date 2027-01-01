"""Manage audit, outcome reporting, and cleanup for a turn execution."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from ai_coding_harness.db import Database
from ai_coding_harness.db.dao.execution_runs import ExecutionStatus, transition
from ai_coding_harness.observability.execution_audit import ExecutionRecorder, sanitize
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.server.output_run_context import (
    current_execution_id,
    current_execution_outcome,
    current_logical_run,
)
from ai_coding_harness.session.context import Session
from ai_coding_harness.tools.review import cleanup_pr_review_snapshots

from .execution import TurnExecution

logger = logging.getLogger(__name__)


class TurnExecutionScope:
    def __init__(self, database: Database | None) -> None:
        self._database = database

    @asynccontextmanager
    async def open(self, execution: TurnExecution) -> AsyncIterator[None]:
        context = execution.context
        session = context.session
        outcome = current_execution_outcome.get()
        audit = await self._start_audit(execution, session)
        context.execution_audit = audit
        try:
            yield
        except (asyncio.CancelledError, GeneratorExit):
            execution.status = ExecutionStatus.CANCELLED
            raise
        except Exception as exc:
            execution.status = ExecutionStatus.FAILED
            execution.detail = {
                "error_type": type(exc).__name__,
                "message": redact(str(exc), execution.terms)[:800],
            }
            raise
        finally:
            if not execution.paused:
                for state in (context.pr, *context.repository_pr.values()):
                    if not state.review_snapshot_dirs:
                        continue
                    try:
                        await cleanup_pr_review_snapshots(context.runtime.backend, state)
                    except Exception:
                        logger.exception("回收 PR 审查快照失败")
            context.execution_audit = None
            if (stop := context.guard.aborted) is not None:
                execution.status = ExecutionStatus.INTERRUPTED
                execution.detail = {"message": stop.marker, **stop.extra}
            if outcome is not None and execution.status != ExecutionStatus.COMPLETED:
                outcome.status = execution.status
                outcome.detail = sanitize(execution.detail, execution.terms)
            if audit is not None:
                await self._finish_audit(execution, session, audit)

    async def _start_audit(self, execution: TurnExecution, session: Session) -> ExecutionRecorder | None:
        execution_id = current_execution_id.get()
        logical_run_id = current_logical_run.get()
        if self._database is None or not execution_id or not logical_run_id:
            return None

        project = getattr(getattr(session, "repo", None), "full_name", "")
        task_id = execution.context.task.task_id if execution.context.task else None
        try:
            async with self._database.session() as db:
                started = await transition(
                    db, execution_id=execution_id, session_id=session.db_id,
                    expected=(ExecutionStatus.RUNNING,), status=ExecutionStatus.RUNNING,
                    project=project, intent=execution.intent,
                    # A retried worker may already have opened a document task before it stopped.
                    **({"task_id": task_id} if task_id is not None else {}),
                )
        except Exception:
            logger.warning("Could not update execution record %s", execution_id, exc_info=True)
            return None
        if started:
            return ExecutionRecorder(
                self._database, execution_id=execution_id, logical_run_id=logical_run_id, terms=execution.terms,
            )
        return None

    async def _finish_audit(self, execution: TurnExecution, session: Session, audit: ExecutionRecorder) -> None:
        task = execution.context.task
        try:
            if self._database is not None and task is not None:
                async with self._database.session() as db:
                    await transition(
                        db, execution_id=audit.execution_id, session_id=session.db_id,
                        expected=(ExecutionStatus.RUNNING,), status=ExecutionStatus.RUNNING,
                        task_id=task.task_id,
                    )
        except Exception:
            logger.warning("Could not finalize execution %s", audit.execution_id, exc_info=True)
        finally:
            await audit.finish()
