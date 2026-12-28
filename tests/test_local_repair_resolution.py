"""Focused work-target validation for completed-review repairs."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.core.tool_errors import BindingError
from ai_coding_harness.db import dao
from ai_coding_harness.server.turn.local_repair import _resolve
from ai_coding_harness.server.turn.task_target import WorkTarget


async def test_binding_head_probe_does_not_read_or_hash_workspace_files():
    from ai_coding_harness.server.turn.local_repair import read_workspace_head

    backend = SimpleNamespace(aexecute=AsyncMock(return_value=SimpleNamespace(
        exit_code=0, output="harness/plan-88-repo-9\n" + "b" * 40,
    )))
    version = await read_workspace_head(backend, "/path with spaces")
    assert version.head_ref == "harness/plan-88-repo-9" and version.head_sha == "b" * 40
    command = backend.aexecute.await_args.args[0]
    assert "'/path with spaces'" in command
    assert "sha256sum" not in command and "git diff" not in command and "ls-files" not in command


class _Rows:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values


class _Database:
    def __init__(self, review, task, submission, plan, checkout, open_pull_ids):
        self.review = review
        self.task = task
        self.submission = submission
        self.plan = plan
        self.checkout = checkout
        self.open_pull_ids = open_pull_ids

    async def scalars(self, query):
        statement = str(query)
        if "FROM reviews" in statement:
            return [self.review]
        if "task_submission_deliveries" in statement:
            return []
        if "FROM pull_requests" in statement:
            return self.open_pull_ids
        raise AssertionError(f"Unexpected scalar query {statement}")

    async def scalar(self, query):
        return SimpleNamespace(repositories=[self.task])

    async def execute(self, query):
        return _Rows([(self.task, self.submission)])

    async def get(self, model, key, **kwargs):
        if model.__name__ == "Plan":
            return self.plan
        if model.__name__ == "PlanCheckout":
            return self.checkout
        raise AssertionError(f"Unexpected lookup {model.__name__} {key}")


def _fixture(open_pull_ids):
    review = SimpleNamespace(
        id=19,
        session_id=48,
        plan_id=88,
        pull_request_id=None,
        submission_id=22,
        stage="local",
        status="completed",
        head_sha="b" * 40,
        base_sha="a" * 40,
        code_revision="e" * 64,
    )
    task = SimpleNamespace(
        task=SimpleNamespace(id=21, user_id=7, session_id=48, plan_id=88, status="active"),
        task_id=21, session_repo_id=20, pull_request_id=37, workspace_version=1,
        identity=SimpleNamespace(platform="github", owner_key="owner", name_key="repo"),
        pull=SimpleNamespace(source="agent", state="open", platform="github", repo_owner="owner", repo_name="repo"),
        branch="plan-88",
        base_ref="main",
        latest_commit_sha="b" * 40,
        latest_head_sha="b" * 40,
    )
    submission = SimpleNamespace(
        id=22,
        task_id=21,
        commit_sha="b" * 40,
        branch="plan-88",
        base_ref="main",
    )
    plan = SimpleNamespace(id=88, session_id=48, status="done")
    checkout = SimpleNamespace(base_ref="main", base_commit="a" * 40)
    session = SimpleNamespace(db_id=48, user_id=7, repositories={20: object()})
    target = WorkTarget(
        task_id=21, review_id=19, operation="repair",
    )
    return _Database(review, task, submission, plan, checkout, open_pull_ids), session, target


@pytest.mark.asyncio
async def test_review_repair_resolves_plan_task_even_when_task_has_open_pr(monkeypatch):
    database, session, target = _fixture([37])
    monkeypatch.setattr(dao, "submissions_for", _submissions)
    monkeypatch.setattr(dao, "task_repository_payload", lambda row, submissions: {"task_id": row.task_id})

    candidate, payload = await _resolve(database, session, target, 19, saved=None)

    assert candidate.task_id == 21
    assert candidate.plan_id == 88
    assert candidate.binding_id == 20
    assert candidate.pull_request_id == 37
    assert candidate.reviewed_sha == "b" * 40
    assert payload == {"task_id": 21}


async def _submissions(database, task_id, session_repo_id):
    assert task_id == 21
    return [database.submission]


@pytest.mark.asyncio
async def test_review_repair_rejects_an_unrelated_open_pr_on_task_branch(monkeypatch):
    database, session, target = _fixture([38])
    monkeypatch.setattr(dao, "submissions_for", _submissions)

    with pytest.raises(BindingError) as error:
        await _resolve(database, session, target, 19, saved=None)

    assert error.value.code == "OPEN_PR"
