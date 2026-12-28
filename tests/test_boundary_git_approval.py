"""Dangerous Git tools wait on a LangGraph checkpoint before executing."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command

from ai_coding_harness.agent.middleware import boundary as boundary_module
from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.middleware.guard import ToolBudgetMiddleware
from ai_coding_harness.config import Settings
from ai_coding_harness.db.dao import interrupts as interrupt_dao
from ai_coding_harness.db.models import AgentSession, TurnInterrupt
from ai_coding_harness.safety import git_approval
from ai_coding_harness.safety.git_approval import GitApprovalContext
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.session.task_context import TaskContext
from tests.interrupt_helpers import submit_choice
from tests.postgres_database import PostgresTestDatabase, postgres_dsn, postgres_url


@pytest.fixture
async def git_db():
    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await database.prepare()
    try:
        async with database.session() as db:
            session = AgentSession(public_id=uuid4())
            db.add(session)
            await db.flush()
        yield database, session.id
    finally:
        await database.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    ("choice", "fingerprint", "expected"),
    [
        ("allow", "unchanged", "executed"),
        ("allow", "changed", "Git 工作区已变化"),
        ("deny", "unchanged", "用户拒绝执行"),
        ("allow", "switched", "任务分支已变化"),
    ],
)
async def test_git_tool_interrupt_and_resume(monkeypatch, git_db, nested, choice, fingerprint, expected):
    database, session_id = git_db
    executed = []
    check = AsyncMock()
    monkeypatch.setattr(boundary_module.TaskGit, "bound", lambda *_: SimpleNamespace(check=check))
    receipt = AsyncMock(return_value={"latest_commit_sha": "a" * 40})
    monkeypatch.setattr(boundary_module, "reconcile_git", receipt)
    task = TaskContext(session_id, 1, "/ai_coding/project/repo", task_id=1, operation="execute")

    async def snapshot(*_args, **_kwargs):
        return {"head_sha": "snapshot-head"}

    async def original_fingerprint(*_args):
        return "unchanged"

    async def current_fingerprint(*_args):
        return fingerprint

    monkeypatch.setattr(git_approval, "_snapshot", snapshot)
    monkeypatch.setattr(git_approval, "workspace_fingerprint", original_fingerprint)
    monkeypatch.setattr(boundary_module, "workspace_fingerprint", current_fingerprint)
    middleware = BoundaryMiddleware(
        policy_for("coder"),
        approval=GitApprovalContext(database, session_id, "/ai_coding/project/repo", SimpleNamespace()),
    )
    request = ToolCallRequest(
        tool_call={"id": "call-1", "name": "execute", "args": {"command": "git commit --amend --no-edit" if nested else "git reset --hard"}},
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

    context = turn_context(task=task)
    config = {"configurable": {"thread_id": "git-test"}}
    async with AsyncPostgresSaver.from_conn_string(checkpoint) as saver:
        await saver.setup()
        stream = await builder.compile(checkpointer=saver).astream_events(
            {}, config, context=context, version="v3"
        )
        async for _ in stream:
            pass
        [pending] = await stream.interrupts()
        assert pending.value["kind"] == "git_approval"
        assert executed == []

    approval_id = pending.value["approval_id"]
    async with database.session() as db:
        row = await interrupts.get_request(db, session_id=session_id, interrupt_id=approval_id, lock=True)
        assert isinstance(row, TurnInterrupt)
        await interrupt_dao.bind_checkpoint(
            db, session_id=session_id, interrupt_id=approval_id, graph_interrupt_id=pending.id, continuation={},
        )
        await submit_choice(db, row, choice)
        response = await interrupts.begin_resume(db, row=row, choice=choice)

    async with AsyncPostgresSaver.from_conn_string(checkpoint) as saver:
        await saver.setup()
        graph = builder.compile(checkpointer=saver)
        snapshot = await graph.aget_state(config)
        assert snapshot.interrupts == (pending,)
        assert context.guard.tool_attempts == 1
        resumed = turn_context(task=task)
        resumed.guard = context.guard.restore(context.guard.checkpoint())
        if fingerprint == "switched":
            check.side_effect = boundary_module.WorkspaceMismatch("任务分支已变化")
        resume = Command(resume={pending.id: response})
        result = await graph.ainvoke(resume, config, context=resumed)
        assert expected in result["result"]
    assert resumed.guard.tool_attempts == 1
    assert receipt.await_count == (2 if executed else 0)
    assert executed == ([request] if expected == "executed" else [])
    async with database.session() as db:
        row = await interrupt_dao.get_interrupt(db, session_id=session_id, interrupt_id=approval_id)
        assert (row.consumed_at is not None) == bool(executed)
