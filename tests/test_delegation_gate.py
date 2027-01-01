"""委派闸门：每次 ``task`` 之前都要有一段新的 ``write_todos``。

规则按**消息区间**算：

- 第一次派发：最近一条 ``HumanMessage`` 之后要有 ``write_todos``；
- 之后每次派发：上一次 ``task`` 结果之后要有新的 ``write_todos``；
- 同一条 AI 消息里并行的 ``write_todos`` + ``task`` 不算（``task`` 可能先执行）。
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables.config import var_child_runnable_config
from langgraph.prebuilt.tool_node import ToolCallRequest

from ai_coding_harness.agent.coder_target import active_coder_target
from ai_coding_harness.agent.middleware import (
    DelegationGateMiddleware,
    LoopGuardMiddleware,
)
from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.session.task_context import TaskContext
from tests.turn_context import bound_context, tool_config, turn_context


@pytest.fixture
def use_state():
    token = var_child_runnable_config.set({"configurable": {}})
    yield
    var_child_runnable_config.reset(token)


def _human(text: str = "实施会话") -> HumanMessage:
    return HumanMessage(content=text)


def _todo(call_id: str = "todo-1") -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": "write_todos", "args": {"todos": []}, "id": call_id}
        ],
    )


def _task_call(call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": "task", "args": {"description": "派子智能体"}, "id": call_id}
        ],
    )


def _task_result(call_id: str) -> ToolMessage:
    """与 deepagents 一致：``task`` 的结果只有 ``tool_call_id``，没有 ``name``。"""
    return ToolMessage(content="子智能体完成", tool_call_id=call_id)


def _request(
    name: str, messages: list[Any] | None, call_id: str = "current"
) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": name, "args": {}, "id": call_id},
        tool=None,
        state=None if messages is None else {"messages": messages},
        runtime=None,
    )


class _Handler:
    """假工具：记下「真跑到了」几次。被拦下的调用不能进工具。"""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, request: ToolCallRequest) -> ToolMessage:
        self.calls += 1
        name = str(request.tool_call.get("name") or "")
        return ToolMessage(
            content="真跑了",
            name=name,
            tool_call_id=str(request.tool_call.get("id") or ""),
        )


async def _run(
    name: str, messages: list[Any] | None, call_id: str = "current"
) -> tuple[Any, _Handler]:
    handler = _Handler()
    out = await DelegationGateMiddleware().awrap_tool_call(
        _request(name, messages, call_id), handler
    )
    return out, handler


@pytest.mark.parametrize("waiting", [True, False], ids=["unconfirmed-plan", "parallel-planner"])
async def test_coder_waits_for_planning_and_confirmation(use_state, waiting):
    coder = {"name": "task", "args": {"subagent_type": "coder"}, "id": "coder"}
    calls = [coder]
    context = turn_context(task=TaskContext(1, 1, "/repo", task_id=16, operation="execute"))
    if waiting:
        context.plan.awaiting_confirmation_id = 42
    else:
        calls.append({"name": "task", "args": {"subagent_type": "planner"}, "id": "planner"})
    var_child_runnable_config.set(tool_config(context))
    request = ToolCallRequest(
        tool_call=coder, tool=None, runtime=None,
        state={"messages": [_human(), _todo(), AIMessage(content="", tool_calls=calls)]},
    )
    handler = _Handler()
    result = await DelegationGateMiddleware().awrap_tool_call(request, handler)
    assert handler.calls == 0
    assert result.status == "error"
    assert ("#42 等待用户确认" if waiting else "规划与实施不能在同一次委派") in result.content


@pytest.mark.parametrize("messages_available", [True, False])
@pytest.mark.parametrize("condition", ["unbound", "verify", "closed", "unconfirmed", "execute", "repair", "deliver"])
async def test_coder_delegation_uses_verified_turn_binding(use_state, messages_available, condition):
    task = None if condition == "unbound" else TaskContext(
        1, 1, "/repo", task_id=16,
        operation=condition if condition in {"verify", "repair", "deliver"} else "execute",
    )
    context = bound_context(task)
    context.task_closed = condition == "closed"
    if condition == "unconfirmed":
        context.plan.awaiting_confirmation_id = 42
    var_child_runnable_config.set(tool_config(context))
    call = {"name": "task", "args": {"subagent_type": "coder"}, "id": "coder"}
    request = ToolCallRequest(
        tool_call=call, tool=None, runtime=None,
        state={"messages": [_human(), _todo(), AIMessage(content="", tool_calls=[call])]} if messages_available else None,
    )
    handler = _Handler()
    result = await DelegationGateMiddleware().awrap_tool_call(request, handler)
    allowed = condition in {"execute", "repair", "deliver"}
    assert handler.calls == int(allowed)
    assert (result.status != "error") == allowed


@pytest.mark.parametrize("change", [
    "backend", "generation", "sandbox", "credentials", "branch", "directory", "repository", "plan", "progress", "review",
])
async def test_coder_tools_stay_on_delegated_target(use_state, change):
    task = TaskContext(
        1, 1, "/repo", task_id=16, plan_id=4, operation="repair", review_id=7,
        submission_id=8, reviewed_sha="a" * 40, progress_sha="b" * 40,
    )
    context = bound_context(task)
    context.plan.bind(4, delivery_only=True)
    var_child_runnable_config.set(tool_config(context))
    request = _request("task", None)
    request.tool_call["args"] = {"subagent_type": "coder"}
    tool = _Handler()

    async def delegate(_):
        assert active_coder_target.get().task.task_id == 16
        workspace = context.workspace
        if change == "generation":
            workspace.sandbox.generation += 1
        elif change == "sandbox":
            workspace.sandbox.id = "replacement"
        elif change == "credentials":
            context.base_workspace[1].credential_version += 1
        elif change == "backend":
            context.runtime = replace(workspace, backend=object())
        elif change == "repository":
            context.session.target_binding.id = 2
        elif change == "plan":
            context.plan.bind(4)
        else:
            changes = {
                "branch": {"branch": "other"}, "directory": {"repo_dir": "/other"},
                "progress": {"progress_sha": "c" * 40}, "review": {"review_id": 10},
            }
            context.runtime = replace(workspace, task=replace(task, **changes[change]))
        return await BoundaryMiddleware(policy_for("coder")).awrap_tool_call(_request("read_file", None), tool)

    result = await DelegationGateMiddleware().awrap_tool_call(request, delegate)
    allowed = change in {"backend", "progress", "review"}
    assert tool.calls == int(allowed)
    assert (result.status != "error") == allowed
    assert active_coder_target.get() is None


class TestFirstDelegation:
    async def test_task_before_any_todo_is_refused(self):
        messages = [_human(), _task_call("current")]

        out, handler = await _run("task", messages)

        assert handler.calls == 0, "没写清单就不能真的派子智能体"
        assert isinstance(out, ToolMessage) and out.status == "error"
        assert "TODO_REQUIRED" in out.content and "write_todos" not in out.content

    async def test_a_todo_after_the_human_message_opens_the_gate(self):
        messages = [_human(), _todo(), _task_call("current")]

        out, handler = await _run("task", messages)

        assert handler.calls == 1
        assert isinstance(out, ToolMessage) and out.status != "error"

    async def test_a_todo_from_the_previous_turn_does_not_count(self):
        """上一轮写过清单，不适用于这一轮。"""
        messages = [_todo(), _human(), _task_call("current")]

        out, handler = await _run("task", messages)

        assert handler.calls == 0
        assert isinstance(out, ToolMessage) and out.status == "error"

    async def test_a_parallel_todo_in_the_same_message_does_not_count(self):
        """同一条 AI 消息里并行发 write_todos + task：task 可能先执行，必须拦。"""
        current = AIMessage(
            content="",
            tool_calls=[
                {"name": "write_todos", "args": {"todos": []}, "id": "todo-1"},
                {"name": "task", "args": {"description": "派"}, "id": "current"},
            ],
        )
        messages = [_human(), current]

        out, handler = await _run("task", messages)

        assert handler.calls == 0
        assert isinstance(out, ToolMessage) and out.status == "error"

    async def test_a_failed_todo_does_not_count(self):
        """被边界拒掉的 write_todos 会留一条 error ToolMessage，按 id 排除。"""
        messages = [
            _human(),
            _todo(),
            ToolMessage(content="越界", tool_call_id="todo-1", status="error"),
            _task_call("current"),
        ]

        out, handler = await _run("task", messages)

        assert handler.calls == 0
        assert isinstance(out, ToolMessage) and out.status == "error"


class TestLaterDelegations:
    async def test_second_task_needs_an_update_after_the_first_result(self):
        """第一次派发前的清单，不能顺延给第二次派发。"""
        messages = [
            _human(),
            _todo(),
            _task_call("task-1"),
            _task_result("task-1"),
            _task_call("current"),
        ]

        out, handler = await _run("task", messages)

        assert handler.calls == 0
        assert isinstance(out, ToolMessage) and out.status == "error"

    async def test_second_task_after_an_update_is_allowed(self):
        messages = [
            _human(),
            _todo(),
            _task_call("task-1"),
            _task_result("task-1"),
            _todo("todo-2"),
            _task_call("current"),
        ]

        out, handler = await _run("task", messages)

        assert handler.calls == 1
        assert isinstance(out, ToolMessage) and out.status != "error"

    async def test_parallel_tasks_share_the_same_boundary(self):
        """同一批并行派发：第一个的结果先回来，也不算第二个的边界。"""
        batch = AIMessage(
            content="",
            tool_calls=[
                {"name": "task", "args": {"description": "coder"}, "id": "task-1"},
                {"name": "task", "args": {"description": "reviewer"}, "id": "task-2"},
            ],
        )
        messages = [_human(), _todo(), batch, _task_result("task-1")]

        out, handler = await _run("task", messages, call_id="task-2")

        assert handler.calls == 1
        assert isinstance(out, ToolMessage) and out.status != "error"


class TestStraightThrough:
    async def test_other_tools_are_untouched(self):
        out, handler = await _run("execute", [_human()])

        assert handler.calls == 1
        assert isinstance(out, ToolMessage) and out.status != "error"

    async def test_without_messages_it_straight_through(self):
        """脚本 / 单测直接跑图时没有 state —— 不受影响。"""
        out, handler = await _run("task", None)

        assert handler.calls == 1
        assert isinstance(out, ToolMessage) and out.status != "error"


class TestOrdering:
    async def test_a_refused_task_does_not_consume_the_repeat_budget(self, use_state):
        from tests.turn_context import tool_config, turn_context

        var_child_runnable_config.set(tool_config(turn_context()))
        gate = DelegationGateMiddleware()
        guard = LoopGuardMiddleware(repeats=2)

        async def inner(request: ToolCallRequest) -> ToolMessage:
            return ToolMessage(
                content="真跑了",
                name="task",
                tool_call_id=str(request.tool_call.get("id") or ""),
            )

        async def pass_through(request: ToolCallRequest) -> ToolMessage:
            return await guard.awrap_tool_call(request, inner)

        messages = [_human(), _task_call("current")]
        blocked = await gate.awrap_tool_call(
            _request("task", messages), pass_through
        )
        assert isinstance(blocked, ToolMessage) and blocked.status == "error"

        messages.insert(1, _todo())
        out = await gate.awrap_tool_call(_request("task", messages), pass_through)
        assert isinstance(out, ToolMessage) and out.status != "error"


@pytest.mark.parametrize("description", ["仅提交已有改动", "实施方案并提交推送", "按报告 #8 修复现有版本"])
async def test_coder_dispatch_uses_description_and_does_not_mutate_plan(use_state, description):
    task = TaskContext(1, 1, "/repo/tasks/16/7", task_id=16, plan_id=4,
                       branch="harness/task-16-repo-7", operation="deliver")
    turn = bound_context(task)
    session = turn.session
    session.target_binding.repository_id = 7
    session.repo = SimpleNamespace(web_url="https://gitee.com/owner/repo")
    session.get_repository = {1: session.target_binding}.__getitem__
    session.for_repository = {1: session}.__getitem__
    run = AsyncMock(return_value=SimpleNamespace(exit_code=0))
    turn.workspace.sandbox.run = run
    turn.bind_workspace(session, turn.workspace.with_task(task, {"base_commit": "a" * 40}))
    turn.plan.bind(4, delivery_only=True)
    var_child_runnable_config.set(tool_config(turn))
    request = _request("task", None)
    request.tool_call["args"] = {"subagent_type": "coder", "description": description}
    before = turn.plan.checkpoint()
    handler = _Handler()

    async def delegate(call):
        assert call.tool_call["args"] == {"subagent_type": "coder", "description": description}
        write = _request("edit_file", None)
        write.tool_call["args"] = {"file_path": task.repo_dir + "/README.md"}
        return await BoundaryMiddleware(policy_for("coder", project_root_override="/repo")).awrap_tool_call(write, handler)

    result = await DelegationGateMiddleware().awrap_tool_call(request, delegate)
    assert result.status != "error" and handler.calls == 1
    run.assert_awaited_once()
    assert turn.plan.checkpoint() == before
