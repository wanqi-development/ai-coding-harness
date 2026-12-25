"""Structural planning and binding rules leave document and Git entry points usable."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.runnables.config import var_child_runnable_config
from pydantic import ValidationError

from ai_coding_harness.agent.target_scope import BindingError
from ai_coding_harness.core.codeplatform import RepoSpec
from ai_coding_harness.server.turn.execution import TurnExecution
from ai_coding_harness.server.turn.graph_runner import TurnGraphRunner
from ai_coding_harness.server.turn.task_target import WorkTarget, bind_work_target
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.work_task import (
    OpenWorkTaskArgs,
    WorkTaskContext,
    build_work_task_tools,
    open_repository_task,
)
from tests.session_factory import single_repo_session
from tests.turn_context import tool_config, turn_context


@pytest.fixture
def session():
    return single_repo_session("session", 1, RepoSpec(owner="team", repo="repo"), user_id=1)


@pytest.mark.parametrize("relation", ["new", "unclear"])
async def test_plain_code_creation_is_rejected_before_any_database_work(session, relation):
    database = Mock()
    result = await open_repository_task(
        WorkTaskContext(database, session), None, relation=relation,
        requirement="新功能或独立 Bug", title="change", base_ref="main",
    )
    assert "先由 Plan 规划并确认" in result
    database.session.assert_not_called()


@pytest.mark.parametrize("operation", ["execute", "resume", "deliver"])
async def test_binding_cannot_bypass_planning_via_new_plain_task(session, operation):
    manager = Mock()
    with pytest.raises(BindingError, match="先由 Plan 规划并确认"):
        await bind_work_target(
            manager, None, None, session, SandboxRuntime(None, None),
            WorkTarget(session_repo_id=1, relation="new", operation=operation, requirement="code"),
        )
    manager.workspaces.prepare_repository.assert_not_called()


async def test_verify_binds_repository_without_creating_code_task(session, monkeypatch):
    workspace = Workspace(None, None, TaskContext(1, 1, "/repo"))
    manager = SimpleNamespace(workspaces=SimpleNamespace(prepare_repository=AsyncMock(return_value=(session, workspace))))
    create = AsyncMock(side_effect=AssertionError("diagnosis must not create a task"))
    monkeypatch.setattr("ai_coding_harness.server.turn.task_target.open_repository_task", create)
    _, bound = await bind_work_target(
        manager, None, None, session, SandboxRuntime(None, None),
        WorkTarget(session_repo_id=1, relation="new", requirement="只查原因"),
    )
    assert bound.task.task_id is None and bound.task.operation == "verify"
    create.assert_not_awaited()


@pytest.mark.parametrize("awaiting", [True, False])
async def test_open_tool_cannot_confirm_new_plan_or_create_unplanned_code_task(session, monkeypatch, awaiting):
    context = turn_context(session=session)
    if awaiting:
        context.plan.awaiting_confirmation_id = 84
    interrupt = Mock(side_effect=AssertionError("binding must not start"))
    monkeypatch.setattr("ai_coding_harness.tools.work_task.interrupt", interrupt)
    tool = next(t for t in build_work_task_tools(WorkTaskContext(None, session, bind_worktree=True)) if t.name == "openWorkTask")
    token = var_child_runnable_config.set(tool_config(context))
    try:
        args = {"requirement_summary": "implement", "relation": "new", "operation": "execute", "session_repo_id": 1}
        if awaiting:
            args["plan_id"] = 84
        result = json.loads(await tool.ainvoke(args))
        assert result["code"] == ("PLAN_AWAITING_CONFIRMATION" if awaiting else "PLAN_REQUIRED")
        assert context.binding_failed
        assert context.plan.confirmed_plan_id is None
        interrupt.assert_not_called()
    finally:
        var_child_runnable_config.reset(token)


@pytest.mark.parametrize("kind", ["code", "documentation", "git"])
def test_open_work_task_schema_and_internal_target_agree(kind):
    args = OpenWorkTaskArgs(requirement_summary="work", relation="new", change_kind=kind)
    assert args.change_kind == WorkTarget(session_repo_id=1, requirement="work", change_kind=kind).change_kind
    assert OpenWorkTaskArgs.model_json_schema()["properties"]["change_kind"]["description"]
    with pytest.raises(ValidationError):
        OpenWorkTaskArgs(requirement_summary="work", relation="new", change_kind="other")


async def test_replayed_binding_cannot_start_a_plan_published_in_this_turn(session, monkeypatch):
    context = turn_context(session=session)
    context.plan.awaiting_confirmation_id = 84
    bind = AsyncMock()
    monkeypatch.setattr("ai_coding_harness.server.turn.graph_runner.bind_work_target", bind)
    runner = TurnGraphRunner(manager=Mock(), approvals=Mock(), records=Mock(), usage=Mock(), database=None)
    graph = SimpleNamespace(graph_input=None)
    item = SimpleNamespace(id="binding", value={
        "plan_id": 84, "relation": "same", "operation": "execute", "requirement": "实施方案",
    })
    await runner._resume_after_workspace_binding(TurnExecution(context, intent="coding", terms=()), graph, item)
    result = json.loads(graph.graph_input.resume["binding"])
    assert result["code"] == "PLAN_AWAITING_CONFIRMATION"
    assert context.binding_failed
    assert context.plan.confirmed_plan_id is None
    bind.assert_not_awaited()


@pytest.mark.parametrize("before,after", [("verify", "execute"), ("execute", "verify"), ("verify", "deliver")])
async def test_existing_task_rebinding_keeps_requested_operation(session, monkeypatch, before, after):
    from ai_coding_harness.server.turn import task_target

    task = TaskContext(1, 1, "/repo", task_id=17, operation=before)
    workspace = Workspace(None, None, task)
    target = WorkTarget(task_id=17, session_repo_id=1, relation="same", operation=after, requirement="原任务")
    monkeypatch.setattr(task_target, "_resolve_task", AsyncMock(return_value=(target, None)))
    payload = {"task_id": 17, "pull_request_id": None, "branch": "fix/existing", "base_ref": "main"}
    validate = AsyncMock(return_value=payload)
    monkeypatch.setattr(task_target, "_task_payload", validate)
    _, bound = await bind_work_target(Mock(), None, None, session, workspace, target)
    assert bound.task.task_id == 17 and bound.task.operation == after
    assert workspace.task.operation == before
    validate.assert_awaited_once()


@pytest.mark.parametrize("allowed", [True, False])
async def test_plan_verification_rebinding_rechecks_executable_stage(session, monkeypatch, allowed):
    from ai_coding_harness.server.turn import task_target

    task = TaskContext(1, 1, "/repo", task_id=17, plan_id=84, operation="verify")
    workspace = Workspace(None, None, task)
    target = WorkTarget(plan_id=84, session_repo_id=1, relation="same", operation="execute", requirement="继续方案")
    monkeypatch.setattr(task_target, "_resolve_task", AsyncMock(return_value=(target, None)))
    payload = {"task_id": 17, "pull_request_id": None, "branch": "plan/84", "base_ref": "main"}
    validate = AsyncMock(return_value=payload)
    monkeypatch.setattr(task_target, "_task_payload", validate)
    prepared = workspace.with_task(replace(task, operation=None), payload)
    manager = SimpleNamespace(workspaces=SimpleNamespace(prepare_plan=AsyncMock(return_value=(session, prepared))))
    confirm = AsyncMock(side_effect=None if allowed else ValueError("方案已完成"))
    records = SimpleNamespace(confirm_plan_target=confirm)
    if allowed:
        _, bound = await bind_work_target(manager, None, records, session, workspace, target)
        assert bound.task.task_id == 17 and bound.task.operation == "execute"
        manager.workspaces.prepare_plan.assert_awaited_once_with(
            session, workspace, 84, expected_binding=1, delivery_only=False,
        )
        validate.assert_awaited_once()
    else:
        with pytest.raises(ValueError, match="已完成"):
            await bind_work_target(manager, None, records, session, workspace, target)
        manager.workspaces.prepare_plan.assert_not_awaited()
        validate.assert_not_awaited()
    assert workspace.task.operation == "verify"
    confirm.assert_awaited_once_with(session, 84, resume=False)
