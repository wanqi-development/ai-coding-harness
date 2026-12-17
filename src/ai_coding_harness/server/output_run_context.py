"""Logical turn and execution identities for durable snapshots and output replay."""

from contextvars import ContextVar

current_execution_id: ContextVar[str | None] = ContextVar("current_execution_id", default=None)
current_logical_run: ContextVar[str | None] = ContextVar("current_logical_run", default=None)
