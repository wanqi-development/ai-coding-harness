from types import SimpleNamespace

import pytest

from ai_coding_harness.agent.plan_scheduler import conflicts, schedule
from ai_coding_harness.tools.structured_plan import _schedule


def step(key, status="pending", *, repo=1, write=None, read=(), needs=(), attempts=0):
    return {
        "step_id": key, "session_repo_id": repo, "status": status, "depends_on": list(needs),
        "write_scope": [key] if write is None else write, "read_scope": list(read), "attempt_count": attempts,
    }


@pytest.mark.parametrize(("a", "b", "overlap"), [
    (step("A", write=["Src/api/"]), step("B", write=["src/api/router.py"]), True),
    (step("A", write=["src/api"]), step("B", write=["src/api2"]), False),
    (step("A", write=["src/api"]), step("B", read=["src/"]), True),
    (step("A", write=[]), step("B"), True),
    (step("A", write=["../outside"]), step("B"), True),
    (step("A", read=["lib"]), step("B", read=["lib"]), False),
    (step("A", write=[]), step("B", repo=2, write=[]), False),
])
def test_conflicts_are_symmetric(a, b, overlap):
    assert conflicts(a, b) == conflicts(b, a) == overlap


def test_transitive_blocking_and_stalled_stage():
    rows = [
        step("C", needs=["B"]), step("B", needs=["A"]), step("A", "failed", attempts=2),
        step("UI", repo=2), step("D", "running"), step("E", needs=["D"]),
    ]
    result = schedule(rows, limit=1, max_retries=1, binding=1)
    assert result.states == {
        "A": "failed", "B": "blocked", "C": "blocked", "UI": "waiting_repository",
        "D": "running", "E": "waiting_dependency",
    }
    assert not result.stalled
    rows[4]["status"] = rows[5]["status"] = "done"
    local = schedule(rows, limit=1, max_retries=1, binding=1)
    assert not local.ready and not local.stalled
    assert schedule(rows, limit=1, max_retries=1, binding=2).ready == ["UI"]
    rows[3]["status"] = "done"
    assert schedule(rows, limit=1, max_retries=1, binding=2).stalled
    retry = schedule(rows, limit=1, max_retries=2, binding=1)
    assert retry.retryable == ["A"] and not retry.stalled


@pytest.mark.parametrize(("enabled", "cap", "system", "effective"), [
    (False, 4, 3, 1), (True, 4, 1, 1), (True, 2, 3, 2), (True, None, 3, 3),
])
def test_capacity_and_resource_decisions(enabled, cap, system, effective):
    plan = SimpleNamespace(parallel_execution=enabled, max_parallelism=cap)
    settings = SimpleNamespace(plan_max_parallelism=system, plan_step_max_failures=2)
    result = _schedule(plan, [step("A", "running"), step("B", read=["A"]), step("C")], settings, 1)
    assert result.limit == effective
    assert result.states["B"] == "waiting_resource"
    assert result.states["C"] == ("waiting_capacity" if effective == 1 else "ready")
    assert result.ready == ([] if effective == 1 else ["C"])
