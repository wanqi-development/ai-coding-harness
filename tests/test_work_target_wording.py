"""Binding and closure consume structured arguments without interpreting user prose."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langgraph.types import Interrupt
from pydantic import ValidationError

from ai_coding_harness.agent.target_scope import BindingError
from ai_coding_harness.agent.turn_context import TurnRequest
from ai_coding_harness.db import dao
from ai_coding_harness.server.turn.graph_runner import TurnGraphRunner
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.turn_context import tool_config, turn_context

MESSAGES = [
    "继续处理", "任务 #20 是背景，本次继续任务 #21", "审查 #18 已解决，本次修复审查 #19",
    "为什么修复会失败？这次请直接修复审查 #19", "Proceed with the previously confirmed task",
]


@pytest.mark.parametrize("message", MESSAGES)
async def test_binding_forwards_structured_target_without_parsing_prose(monkeypatch, message):
    session = SimpleNamespace(db_id=48, user_id=7)
    context = turn_context(TurnRequest(message=message), session=session)
    bind = AsyncMock(side_effect=BindingError("CHECKOUT_MISSING", "missing checkout"))
    monkeypatch.setattr("ai_coding_harness.server.turn.graph_runner.bind_work_target", bind)
    runner = TurnGraphRunner(manager=None, approvals=None, records=None, usage=None, database=None)
    graph = SimpleNamespace()
    item = Interrupt(value={
        "task_id": 21, "review_id": 19, "session_repo_id": 20,
        "operation": "repair", "relation": "same", "requirement": "fix the confirmed review",
    }, id="bind")
    await runner._resume_after_workspace_binding(SimpleNamespace(context=context, terms=[]), graph, item)
    bind.assert_awaited_once()
    assert bind.await_args.args[5].task_id == 21
    assert bind.await_args.args[5].review_id == 19
    assert "user_message" not in bind.await_args.kwargs
    assert context.target_scope.task_id == 21
    assert json.loads(graph.graph_input.resume["bind"])["code"] == "CHECKOUT_MISSING"


def _close_tool(monkeypatch, *, repository_only=False):
    session = SimpleNamespace(db_id=48, user_id=7, request_actor_id=None)
    sql = object()
    database = MagicMock()
    database.session.return_value.__aenter__ = AsyncMock(return_value=sql)
    database.session.return_value.__aexit__ = AsyncMock(return_value=False)
    task = SimpleNamespace(id=21, status="closed", finished_at="finished")
    close = AsyncMock(return_value=task)
    lookup = AsyncMock(return_value=task)
    monkeypatch.setattr(dao, "close_work_task", close)
    monkeypatch.setattr(dao, "get_task_by_id", lookup)
    monkeypatch.setattr(dao, "submissions_for", AsyncMock(return_value=[]))
    monkeypatch.setattr(dao, "work_task_payload", lambda task, submissions: {"task_id": task.id, "status": task.status})
    tools = build_work_task_tools(WorkTaskContext(database, session, repository_only=repository_only))
    return next(tool for tool in tools if tool.name == "closeWorkTask"), session, close, lookup


@pytest.mark.parametrize("message", MESSAGES)
async def test_closure_uses_task_argument_after_main_agent_confirms_authorization(monkeypatch, message):
    tool, session, close, lookup = _close_tool(monkeypatch)
    context = turn_context(TurnRequest(message=message), session=session)
    result = json.loads(await tool.ainvoke(
        {"task_id": 21, "reason": "user confirmed closure"}, config=tool_config(context),
    ))
    assert result["ok"] and result["task_id"] == 21
    assert close.await_args.kwargs["task_id"] == 21
    assert close.await_args.kwargs["session"] is session
    lookup.assert_awaited_once()


@pytest.mark.parametrize("repository_only,reason", [(True, "confirmed"), (False, "   ")])
async def test_invalid_closure_still_fails_before_database_access(monkeypatch, repository_only, reason):
    tool, session, close, lookup = _close_tool(monkeypatch, repository_only=repository_only)
    result = json.loads(await tool.ainvoke({"task_id": 21, "reason": reason}, config=tool_config(turn_context(session=session))))
    assert result["ok"] is False
    close.assert_not_awaited()
    lookup.assert_not_awaited()


async def test_closure_preserves_persisted_lifecycle_and_ownership_rejection(monkeypatch):
    tool, session, close, lookup = _close_tool(monkeypatch)
    context = turn_context(session=session)
    for response in (None, ValueError("open PR prevents closure")):
        close.return_value = response
        close.side_effect = response if isinstance(response, Exception) else None
        result = json.loads(await tool.ainvoke({"task_id": 21, "reason": "confirmed"}, config=tool_config(context)))
        assert result["ok"] is False and result["code"] == "TASK_STATE_BLOCKED"
    lookup.assert_not_awaited()


@pytest.mark.parametrize("task_id", [0, -1])
async def test_closure_schema_retains_positive_task_id_validation(monkeypatch, task_id):
    tool, session, close, _ = _close_tool(monkeypatch)
    with pytest.raises(ValidationError):
        await tool.ainvoke({"task_id": task_id, "reason": "confirmed"}, config=tool_config(turn_context(session=session)))
    close.assert_not_awaited()
