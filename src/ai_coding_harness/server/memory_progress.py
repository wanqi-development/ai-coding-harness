"""Per-refresh counters and bounded diagnostics, outside persisted graph state."""

from __future__ import annotations

import logging
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

from .memory_diagnostics import failure_detail

_logger = logging.getLogger("ai_coding_harness.server.repository_memory")
current: ContextVar[Progress | None] = ContextVar("repository_refresh", default=None)
_node = ContextVar("memory_node", default=("-", "-"))


def record(event, **fields):
    progress = current.get()
    if progress:
        progress.log(event, **fields)


def record_correction(*, attempt: int, success: bool, started: float):
    """Log only the outcome of a correction, never its prompt or response."""
    record("correction", correction_attempt=attempt, correction_status="success" if success else "failed",
           duration_ms=int((perf_counter() - started) * 1000))


@contextmanager
def node(name, batch="-"):
    token = _node.set((name, batch))
    try:
        yield
    except Exception as exc:
        if progress := current.get():
            progress.failure(exc)
            progress.send("failed")
        raise
    finally:
        _node.reset(token)


class Progress:
    def __init__(self, trace, notify):
        self.trace = trace
        self.notify = notify
        self.counts = {"total": None, "completed": 0, "failed": 0, "blocked": 0, "restored": 0,
                       "created": 0, "updated": 0, "reused": 0, "deleted": 0}
        self.timed_out = False
        # Immutable Git object IDs only. Never share file paths or contents across refreshes.
        self.blob_status: dict[str, str] = {}

    def log(self, event, **fields):
        trace = self.trace
        name, batch = _node.get()
        _logger.info(
            "refresh_id=%s repository_id=%s target_commit=%s stage=%s node=%s batch=%s "
            "elapsed_ms=%d event=%s %s",
            trace.refresh_id, trace.repository_id, trace.target or "-", trace.stage, name, batch,
            int((perf_counter() - trace.started) * 1000), event,
            " ".join(f"{key}={value}" for key, value in fields.items()),
        )

    def send(self, status, **extra):
        trace = self.trace
        name, batch = _node.get()
        self.log("progress", status=status, **self.counts, **extra)
        if self.notify:
            self.notify(dict(refresh_id=trace.refresh_id, repository_id=trace.repository_id,
                             commit=trace.target, stage=trace.stage, node=name, batch=batch,
                             status=status, **self.counts, **extra))

    def planned(self, plan, batches):
        counts = Counter(op.op for _, op in plan.analysis.documents.entries())
        restored = sum(len(result.documents) for result in batches.values())
        self.counts.update(total=len(plan.targets) - restored, restored=restored,
                           created=counts["create"], updated=counts["update"],
                           reused=counts["reuse"], deleted=counts["delete"])
        self.send("planned", scope=plan.analysis.scope)

    def batch(self, result):
        key = "completed" if result.status == "success" else result.status
        partial = len(result.documents) if result.status == "failed" else 0
        self.counts["completed"] += partial
        self.counts[key] += len(result.batch.numbers) - partial
        self.send(result.status, size=len(result.batch.numbers))

    def failure(self, exc):
        self.log("node_failure", diagnostic=failure_detail(exc))


def usage(reply, key):
    data = getattr(reply, "usage_metadata", None)
    value = data.get(key) if isinstance(data, dict) else None
    return value if type(value) is int and value >= 0 else "unknown"
