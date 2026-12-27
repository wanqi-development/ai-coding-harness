"""Structural planning and binding rules leave document and Git entry points usable."""

from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.core.codeplatform import RepoSpec
from ai_coding_harness.server.turn.binding_service import WorkspaceBindingService
from ai_coding_harness.tools.work_task import (
    OpenWorkTaskArgs,
    WorkTaskContext,
    build_work_task_tools,
)
from tests.session_factory import single_repo_session
from tests.turn_context import tool_config, turn_context


@pytest.fixture
def session():
    return single_repo_session("session", 1, RepoSpec(owner="team", repo="repo"), user_id=1)


@pytest.mark.parametrize("target", [
    {"session_repo_id": 3}, {"pr_number": 1}, {"task_id": 1, "plan_id": 2},
    {"document": {"session_repo_ids": [], "requirement": "x"}},
    {"document": {"session_repo_ids": [1], "requirement": " "}},
    {"task_id": 1, "operation": "execute"}, {},
])
def test_open_rejects_ambiguous_targets(target):
    with pytest.raises(ValueError):
        OpenWorkTaskArgs.model_validate({"target": target})


@pytest.mark.parametrize("target", [
    {"task_id": 2}, {"plan_id": 3}, {"session_repo_id": 4, "pr_number": 1},
    {"document": {"session_repo_ids": [1, 2], "requirement": "README"}},
])
def test_open_accepts_one_business_target(target):
    args = OpenWorkTaskArgs.model_validate({"target": target})
    assert args.target.model_dump(exclude_none=True) == target


async def test_open_cannot_start_a_plan_published_in_this_turn(session):
    context = turn_context(session=session)
    context.plan.awaiting_confirmation_id = 84
    context.target_scope.task_id = 2
    context.binding_service = WorkspaceBindingService(manager=None, database=None, records=None, bind_fn=AsyncMock())
    start = next(t for t in build_work_task_tools(WorkTaskContext(None, session)) if t.name == "startTaskWork")
    result = await start.ainvoke({"task_id": 2}, config=tool_config(context))
    assert "PLAN_AWAITING_CONFIRMATION" in result
