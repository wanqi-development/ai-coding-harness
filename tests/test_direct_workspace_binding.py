"""Direct binding and rejection before ToolNode dispatch."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.turn.binding_service import WorkspaceBindingService
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.context import get_configurable
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.test_turn_context_middleware import _Recorder
from tests.turn_context import turn_context


def _setup():
    session = SimpleNamespace(db_id=1, user_id=2, target_binding=None, repo=None)
    scoped = SimpleNamespace(db_id=1, user_id=2, repo=SimpleNamespace(full_name="test/repo"))
    task = TaskContext(1, 3, "/project/repo", task_id=5, plan_id=7, operation="verify")
    bind = AsyncMock(return_value=(scoped, Workspace(None, None, task)))
    context = turn_context(session=session)
    context.binding_service = WorkspaceBindingService(manager=None, database=None, records=None, bind_fn=bind)
    return context, bind


@pytest.mark.parametrize("mixed", [True, False])
async def test_compiled_agent_dispatch(mixed):
    context, bind = _setup()
    dispatched = []

    class Probe(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            dispatched.append(request.tool_call["name"])
            return await handler(request)

    @tool
    def probe() -> str:
        """Probe project identity."""
        return get_configurable("project_id")

    class Script(_Recorder):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if messages[-1].type == "human":
                calls = [{"name": "openWorkTask", "id": "bind", "args": {
                    "action": "verify", "target": {"task_id": 5},
                }}]
                if mixed:
                    calls.append({"name": "probe", "args": {}, "id": "other"})
            elif not mixed and messages[-1].type == "tool" and messages[-1].tool_call_id == "bind":
                calls = [{"name": "probe", "args": {}, "id": "other"}]
            else:
                return super()._generate(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=calls))])

    tools = build_work_task_tools(WorkTaskContext(None, context.session, bind_worktree=True))
    agent = build_agent(
        model=Script(), backend=None, tools=[*tools, probe], store=None, checkpointer=None,
        system_prompt="test", middleware=[Probe(), BoundaryMiddleware(policy_for("main"))],
    )
    result = await agent.ainvoke({"messages": [("user", "bind")]}, context=context)
    outputs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in outputs] == ["bind", "other"]
    if mixed:
        assert not dispatched and all(m.status == "error" for m in outputs)
        bind.assert_not_awaited()
    else:
        assert dispatched == ["openWorkTask", "probe"]
        assert outputs[-1].content == "test/repo"
        assert "bind" in context.binding_receipts
        assert context.plan.plan_id == 7 and context.plan.confirmed_plan_id is None
        bind.assert_awaited_once()


async def test_structured_call_ignores_legacy_override():
    from ai_coding_harness.tools.work_task import OpenWorkTaskArgs

    args = OpenWorkTaskArgs.model_validate({
        "target": {"session_repo_id": 3}, "action": "execute",
        "operation": "execute", "change_kind": "git", "relation": "same",
    })
    assert not args.model_fields_set.intersection({"operation", "change_kind", "relation"})


async def test_duplicate_call_and_conflicts():
    context, bind = _setup()
    run = context.binding_service.bind_tool
    args = {"task_id": 5, "operation": "verify", "requirement": ""}
    first, second = await asyncio.gather(*(run(context, args, call_id="a", terms=()) for _ in range(2)))
    assert first == second and json.loads(first)["task_id"] == 5
    before = context.target_scope.session_repo_id
    fallback = await run(context, {**args, "task_id": None, "session_repo_id": 3}, call_id="c", terms=())
    assert json.loads(fallback)["code"] == "TARGET_MISMATCH"
    assert context.target_scope.session_repo_id == before
    for call_id in ("a", "b"):
        result = await run(context, dict(args, task_id=6), call_id=call_id, terms=())
        assert json.loads(result)["code"] == "TARGET_MISMATCH"
        assert context.binding_failed and context.task.task_id == 5
    bind.assert_awaited_once()


@pytest.mark.parametrize("choice", ["allow", "deny"])
async def test_direct_binding_then_real_interrupt_rebuild(choice):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    from ai_coding_harness.server.turn.continuation import TurnContinuation

    context, bind = _setup()
    base_session, base_runtime = context.base_workspace
    saved = InMemorySaver()
    executed = []

    @tool
    def approve() -> str:
        """Request permission before executing."""
        decision = interrupt({"kind": "git_approval", "approval_id": "approval"})
        if decision == "allow":
            executed.append("executed")
        return decision

    class Script(_Recorder):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if messages[-1].type == "human":
                call = {"name": "openWorkTask", "id": "bind", "args": {
                    "target": {"task_id": 5}, "action": "verify",
                }}
            elif messages[-1].type == "tool" and messages[-1].tool_call_id == "bind":
                call = {"name": "approve", "id": "approval-call", "args": {}}
            else:
                return super()._generate(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    def graph():
        return build_agent(
            model=Script(), backend=None,
            tools=[*build_work_task_tools(WorkTaskContext(None, base_session, bind_worktree=True)), approve],
            store=None, checkpointer=saved, system_prompt="test", middleware=[],
        )

    config = {"configurable": {"thread_id": "direct"}}
    original = graph()
    await original.ainvoke({"messages": [("user", "bind then approve")]}, config, context=context)
    pending, = (await original.aget_state(config)).interrupts
    assert pending.value["kind"] == "git_approval"
    bind.assert_awaited_once()
    assert not executed
    collector = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(text="", parts=[], run_events=[]),
        run_log=SimpleNamespace(usage_snapshot=dict),
    )
    continuation = TurnContinuation.capture(context, collector, ())
    service = WorkspaceBindingService(manager=None, database=None, records=None, bind_fn=bind)
    scoped, workspace = await service.restore(base_session, base_runtime, continuation.workspace_checkpoint())
    resumed = continuation.restore_context(scoped, workspace, message="original")
    resumed.binding_service = service
    rebuilt = graph()
    result = await rebuilt.ainvoke(Command(resume={pending.id: choice}), config, context=resumed)
    assert executed == (["executed"] if choice == "allow" else [])
    assert bind.await_count == 2
    assert "saved" in bind.await_args.kwargs
    assert len([m for m in result["messages"] if getattr(m, "tool_call_id", None) == "bind"]) == 1
    assert not (await rebuilt.aget_state(config)).interrupts


@pytest.mark.parametrize("state", [
    {"binding_version": 3},
    {"binding_version": True},
    {"binding_version": 2, "graph_version": 1, "binding_mode": "direct", "task_context": None},
    {"binding_version": 1, "graph_version": 1, "binding_mode": "direct"},
    {"binding_mode": "interrupt"},
    {"binding_version": 2},
    {"binding_version": 2, "task_context": {"session_id": 1, "session_repo_id": 3, "task_id": 5}},
])
def test_unknown_or_incomplete_checkpoint_is_rejected(state):
    from ai_coding_harness.server.turn.continuation import TurnContinuation

    with pytest.raises(ValueError):
        TurnContinuation(state, None, {}).workspace_checkpoint()
