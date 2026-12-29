"""Deterministic decisions shared by plan reads and locked mutations."""

from dataclasses import dataclass
from graphlib import TopologicalSorter

from ai_coding_harness.db.dao.plan_conflicts import scopes_overlap
from ai_coding_harness.db.dao.structured_plans import scope_paths


def conflicts(a: dict, b: dict) -> bool:
    if a["session_repo_id"] != b["session_repo_id"]:
        return False
    left, right = scope_paths(a["write_scope"]), scope_paths(b["write_scope"])
    return (
        scopes_overlap(left, right)
        or bool(a.get("read_scope") and scopes_overlap(scope_paths(a["read_scope"]), right))
        or bool(b.get("read_scope") and scopes_overlap(scope_paths(b["read_scope"]), left))
    )


@dataclass(frozen=True)
class Schedule:
    limit: int
    states: dict[str, str]
    ready: list[str]
    retryable: list[str]
    stalled: bool

    @property
    def complete(self) -> bool:
        return bool(self.states) and all(status == "done" for status in self.states.values())


def schedule(
    steps: list[dict], *, limit: int, max_retries: int, binding: int | None = None,
) -> Schedule:
    """Evaluate a snapshot. Ready entries are alternatives, not reserved slots."""
    running = [s for s in steps if s["status"] == "running"]
    graph = {s["step_id"]: s["depends_on"] for s in steps}
    states = {s["step_id"]: s["status"] for s in steps}
    blocked = set()
    for key in TopologicalSorter(graph).static_order():
        if states[key] == "failed" or any(parent in blocked for parent in graph[key]):
            blocked.add(key)

    ready, retryable = [], []
    for step in steps:
        key, status = step["step_id"], step["status"]
        if status not in ("pending", "failed"):
            continue
        if (status == "failed" and step.get("requires_replan")) or step.get("attempt_count", 0) > max_retries:
            states[key] = "failed"
            continue
        elif any(parent in blocked for parent in graph[key]):
            states[key] = "blocked"
        elif any(states[parent] != "done" for parent in graph[key]):
            states[key] = "waiting_dependency"
        elif any(conflicts(step, other) for other in running):
            states[key] = "waiting_resource"
        elif len(running) >= limit:
            states[key] = "waiting_capacity"
        elif status == "failed":
            states[key] = "retryable"
            retryable.append(key)
        else:
            states[key] = "ready"
            ready.append(key)
    # Compute termination before projecting the claim list onto one checkout.
    stalled = not running and not ready and not retryable and "failed" in states.values()
    if binding is not None:
        for step in steps:
            if step["status"] in ("pending", "failed") and step["session_repo_id"] not in (None, binding):
                states[step["step_id"]] = "waiting_repository"
        ready = [key for key in ready if states[key] == "ready"]
        retryable = [key for key in retryable if states[key] == "retryable"]
    return Schedule(limit, states, ready, retryable, stalled)
