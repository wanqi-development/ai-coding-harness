"""Dangerous Git tools wait on a LangGraph checkpoint before executing."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command

from ai_coding_harness.agent.middleware import boundary as boundary_module
from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.middleware.guard import ToolBudgetMiddleware
from ai_coding_harness.agent.turn_state import TurnState, TurnStop
from ai_coding_harness.safety.git_approval import GitApprovalContext
from ai_coding_harness.safety.policy import policy_for
from tests.postgres_database import postgres_dsn


class _Db:
    @asynccontextmanager
    async def session(self):
        yield object()


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    ("choice", "fingerprint", "expected"),
    [
        ("allow", "unchanged", "executed"),
        ("allow", "changed", "Git 工作区已变化"),
        ("deny", "unchanged", "用户拒绝执行"),
        ("terminate", "unchanged", None),
    ],
)
async def test_git_tool_interrupt_and_resume(monkeypatch, tmp_path, nested, choice, fingerprint, expected):
    row = SimpleNamespace(id="approval-1", choice=None, details={"fingerprint": "unchanged"})
    payload = {"approval_id": row.id, "kind": "git_approval"}
    executed = []

    async def create(*_args, **_kwargs):
        return row

    async def consume(*_args, **_kwargs):
        return True

    async def current_fingerprint(*_args):
        return fingerprint

    monkeypatch.setattr(boundary_module, "create_git_approval", create)
    monkeypatch.setattr(boundary_module, "interrupt_payload", lambda _: payload)
    monkeypatch.setattr(boundary_module, "workspace_fingerprint", current_fingerprint)
    monkeypatch.setattr(boundary_module.dao, "consume_approval", consume)
    middleware = BoundaryMiddleware(
        policy_for("coder"),
        approval=GitApprovalContext(_Db(), 1, "/ai_coding/project/repo", SimpleNamespace()),
    )
    request = ToolCallRequest(
        tool_call={"id": "call-1", "name": "execute", "args": {"command": "git reset --hard"}},
        tool=None,
        state=None,
        runtime=None,
    )

    async def handler(call):
        executed.append(call)
        return ToolMessage(content="executed", tool_call_id="call-1")

    async def run_tool(_state):
        async def check_boundary(call):
            return await middleware.awrap_tool_call(call, handler)

        result = await ToolBudgetMiddleware(agent="coder", limit=1).awrap_tool_call(request, check_boundary)
        return {"result": result.content}

    builder = StateGraph(dict)
    builder.add_node("tool", run_tool)
    builder.add_edge(START, "tool")
    if nested:
        child = builder.compile()

        async def delegate(state):
            return await child.ainvoke(state)

        builder = StateGraph(dict)
        builder.add_node("delegate", delegate)
        builder.add_edge(START, "delegate")

    checkpoint = postgres_dsn()
    from tests.turn_context import turn_context

    state = TurnState()
    context = turn_context(state)
    config = {"configurable": {"thread_id": "git-test", "turn_state": state}}
    async with AsyncPostgresSaver.from_conn_string(checkpoint) as saver:
        await saver.setup()
        stream = await builder.compile(checkpointer=saver).astream_events(
            {}, config, context=context, version="v3"
        )
        async for _ in stream:
            pass
        [pending] = await stream.interrupts()
        assert pending.value == payload
        assert executed == []

    async with AsyncPostgresSaver.from_conn_string(checkpoint) as saver:
        await saver.setup()
        graph = builder.compile(checkpointer=saver)
        snapshot = await graph.aget_state(config)
        assert snapshot.interrupts == (pending,)
        assert context.guard.tool_attempts == 1
        resumed = turn_context()
        resumed.guard = context.guard.restore(context.guard.checkpoint())
        config["configurable"]["turn_state"] = resumed.state
        row.choice = choice
        resume = Command(resume={pending.id: {"approval_id": row.id, "choice": choice}})
        if choice == "terminate":
            with pytest.raises(TurnStop):
                await graph.ainvoke(resume, config, context=resumed)
        else:
            result = await graph.ainvoke(resume, config, context=resumed)
            assert expected in result["result"]
    assert resumed.guard.tool_attempts == 1
    assert executed == ([request] if expected == "executed" else [])
