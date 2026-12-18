"""Logical turn and execution identities for durable snapshots and output replay."""

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from ai_coding_harness.db.dao.execution_runs import ExecutionStatus

current_execution_id: ContextVar[str | None] = ContextVar("current_execution_id", default=None)
current_logical_run: ContextVar[str | None] = ContextVar("current_logical_run", default=None)


@dataclass
class ExecutionOutcome:
    status: ExecutionStatus = ExecutionStatus.COMPLETED
    detail: dict[str, Any] | None = None


current_execution_outcome: ContextVar[ExecutionOutcome | None] = ContextVar("current_execution_outcome", default=None)
