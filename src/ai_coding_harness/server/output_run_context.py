"""Per-task run identity used by durable output snapshots."""

from contextvars import ContextVar

current_output_run: ContextVar[str | None] = ContextVar("current_output_run", default=None)
