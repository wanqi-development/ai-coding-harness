"""Missing bindings return structured facts without executing repository operations."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import ModelRequest
from langchain_core.messages import AIMessage, SystemMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from ai_coding_harness.agent.middleware.work_task_binding import (
    WorkTaskBindingMiddleware,
)
from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.config import Settings
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.git import build_pr_tools
from ai_coding_harness.tools.register import build_main_tools


def context(task=None):
    session = Session("s", 1, user_id=7)
    runtime = Workspace(None, None, task) if task else SandboxRuntime(None, None)
    return TurnContext(session, runtime, TurnRequest(message="创建 PR"))


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    ("create_pr", {"title": "t", "body": "b", "task_id": 16}),
    ("comment_pr", {"number": 1, "body": "b"}),
    ("close_pr", {"number": 1}),
    ("get_pr_info", {"source": "o/r"}),
    ("list_pr_comments", {"number": 1}),
])
async def test_unbound_pr_tools_have_matching_schema_and_only_return_facts(name, args):
    settings = Settings(_env_file=None)
    stub = next(t for t in build_pr_tools(settings, None) if t.name == name)
    from ai_coding_harness.core.codeplatform import RepoSpec
    real = next(t for t in build_pr_tools(settings, RepoSpec(owner="o", repo="r")) if t.name == name)
    assert stub.args_schema.model_json_schema() == real.args_schema.model_json_schema()
    result = json.loads(await stub.ainvoke(args))
    assert result["code"] == "WORKSPACE_REQUIRED"
    assert result["ok"] is False and set(result) == {"ok", "code", "message"}


@pytest.mark.asyncio
@pytest.mark.parametrize("task,failed,allowed", [
    (None, False, False),
    (TaskContext(1, 8, "/repo"), False, False),
    (TaskContext(1, 8, "/repo", task_id=16), False, True),
    (TaskContext(1, 8, "/repo", task_id=16), True, False),
])
async def test_business_gate_checks_actual_task_before_handler(task, failed, allowed):
    turn = context(task)
    turn.binding_failed = failed
    call = {"name": "create_pr", "args": {"title": "t", "body": "b", "task_id": 16}, "id": "c", "type": "tool_call"}
    request = ToolCallRequest(tool_call=call, tool=None, state={}, runtime=SimpleNamespace(context=turn))
    handler = AsyncMock(return_value="executed")
    result = await WorkTaskBindingMiddleware().awrap_tool_call(request, handler)
    assert handler.await_count == int(allowed)
    if not allowed:
        assert result.status == "error"
        assert json.loads(result.content)["code"] == "WORKSPACE_REQUIRED"


@pytest.mark.asyncio
async def test_state_is_rebuilt_each_model_call_and_scope_is_preserved():
    turn = context()
    turn.target_scope.task_id = 16
    middleware = WorkTaskBindingMiddleware()
    request = ModelRequest(model=SimpleNamespace(), tools=[], messages=[],
                           system_message=SystemMessage(content="base"),
                           runtime=SimpleNamespace(context=turn))
    seen = []

    async def handler(value):
        seen.append(value.system_message.text)
        return AIMessage(content="ok")

    await middleware.awrap_model_call(request, handler)
    assert "尚未成功绑定" in seen[-1]
    task = TaskContext(1, 8, "/repo", task_id=16, branch="task-16", operation="deliver")
    turn.bind_workspace(turn.session, Workspace(None, None, task))
    await middleware.awrap_model_call(request, handler)
    assert '"operation": "deliver"' in seen[-1]
    assert "尚未成功绑定" not in seen[-1]
    turn.binding_failed = True
    await middleware.awrap_model_call(request, handler)
    assert "禁止切换目标" in seen[-1]
    assert turn.target_scope.task_id == 16


def test_unbound_coding_registry_keeps_business_tools():
    turn = context()
    tools = build_main_tools(Settings(_env_file=None), SimpleNamespace(name="search"),
                             SimpleNamespace(name="fetch"), turn.session, turn.runtime,
                             database=object())
    names = {tool.name for tool in tools}
    assert {"create_pr", "comment_pr", "close_pr", "openWorkTask", "updateWorkTask"} <= names
    assert "execute" not in names


@pytest.mark.asyncio
async def test_candidate_query_respects_user_session_and_preserves_state(tmp_path):
    from dataclasses import replace

    from ai_coding_harness.db import dao
    from ai_coding_harness.db.dao.work_tasks import list_session_task_candidates
    from ai_coding_harness.db.models import WorkTask
    from tests.test_work_tasks import _database

    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            task = await dao.create_work_task(sql, session=db.owner, session_repo_id=db.binding_id,
                                              title="target", requirement_summary="target")
            task_id = task.id
        for owner in (replace(db.owner, user_id=999), replace(db.owner, db_id=999)):
            async with db.session() as sql:
                assert await list_session_task_candidates(sql, session=owner) == []
        async with db.session() as sql:
            candidates = await list_session_task_candidates(sql, session=db.owner)
            assert [row["task_id"] for row in candidates] == [task_id]
            assert (await sql.get(WorkTask, task_id)).status == "active"
        turn = context()
        turn.session = replace(db.owner, _target_id=None)
        seen = []

        async def handler(value):
            seen.append(value.system_message.text)
            return AIMessage(content="ok")

        request = ModelRequest(model=SimpleNamespace(), tools=[], messages=[],
                               runtime=SimpleNamespace(context=turn))
        await WorkTaskBindingMiddleware(db).awrap_model_call(request, handler)
        assert f'"task_id": {task_id}' in seen[0]
        assert turn.task is None


def test_boundary_exposes_business_tools_only_to_coding_main():
    from dataclasses import replace

    from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
    from ai_coding_harness.agent.profiles import profile_for
    from tests.agent_middleware import middleware_context

    turn = context()
    base = middleware_context("main", SimpleNamespace())
    for intent, role, visible in (("coding", "main", True),
                                  ("plan", "main", False), ("coding", "coder", False)):
        ctx = replace(base, session=turn.session, runtime=turn.runtime,
                      profile=profile_for(intent), role=role)
        policy = BoundaryMiddleware.build(ctx)._policy
        assert ("create_pr" not in policy.hidden_tools) == visible
        assert "execute" in policy.hidden_tools
        assert WorkTaskBindingMiddleware.should_load(ctx) == visible


async def test_invalid_target_returns_only_validation_facts():
    from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools

    tools = build_work_task_tools(WorkTaskContext(None, SimpleNamespace()))
    opened = next(t for t in tools if t.name == "openWorkTask")
    reply = await opened.ainvoke({
        "type": "tool_call", "id": "bad-input", "name": opened.name,
        "args": {"target": {"task_id": "private-value", "private-key": "private-content"}},
    })
    assert reply.status == "error" and "private" not in reply.content
    payload = json.loads(reply.content)
    assert payload["code"] == "INVALID_ARGUMENTS" and payload["ok"] is False
    assert "int_type" in {item["type"] for item in payload["details"]["errors"]}
