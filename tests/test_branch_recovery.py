"""Real worktree, graph interruption, durable user choice and one-shot branch recovery."""

import json

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command

from ai_coding_harness.db.dao import interrupts as interrupt_dao
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.task_git import WorkspaceMismatch
from ai_coding_harness.server.turn.branch_recovery import _inspect
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests import test_task_git
from tests.git_repo import git, requires_git
from tests.interrupt_helpers import submit_choice

workspace = test_task_git.linked

@requires_git
@pytest.mark.parametrize("case", ["allow", "deny", "changed", "dirty", "moved", "attached"])
async def test_recovery_rechecks_on_resume(workspace, case):
    turn, guard, checkout, runtime, middleware = workspace
    db = middleware._database
    key = db.binding_id
    if case == "attached":
        git(checkout, "switch", "-c", "other")
    else:
        git(checkout, "switch", "--detach")
    tools = build_work_task_tools(WorkTaskContext(db, db.owner))
    graph = StateGraph(MessagesState)
    graph.add_node("recover", ToolNode(tools, handle_tool_errors=False))
    graph.add_edge(START, "recover")
    runner = graph.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "recover"}}
    call = {"name": "recoverTaskBranch", "id": "recovery-call",
            "args": {"task_id": guard.task_id, "session_repo_id": key}}
    initial = await runner.ainvoke({"messages": [AIMessage(content="", tool_calls=[call])]}, config, context=turn)
    assert "__interrupt__" in initial, initial["messages"][-1].content
    pending, = initial["__interrupt__"]
    assert git(checkout, "branch", "--show-current").strip() == ("other" if case == "attached" else "")
    async with db.session() as sql:
        row = await interrupts.get_request(sql, session_id=db.owner.db_id,
                                           interrupt_id=pending.value["approval_id"], lock=True)
        assert row.payload["action"] == "recoverTaskBranch" and guard.branch in row.payload["command"]
        await interrupt_dao.bind_checkpoint(
            sql, session_id=db.owner.db_id, interrupt_id=row.id, graph_interrupt_id=pending.id, continuation={},
        )
        choice = "deny" if case == "deny" else "allow"
        await submit_choice(sql, row, choice)
        response = await interrupts.begin_resume(sql, row=row, choice=choice)
    if case == "changed":
        git(checkout, "switch", "-c", "unexpected")
    elif case == "moved":
        git(checkout, "switch", guard.branch)
        git(checkout, "commit", "--allow-empty", "-qm", "moved")
        git(checkout, "switch", "--detach", guard.base)
    elif case == "dirty":
        (checkout / "draft").write_text("keep")
    result = await runner.ainvoke(Command(resume={pending.id: response}), config, context=turn)
    reply = json.loads(result["messages"][-1].content)
    accepted = case in {"attached", "allow"}
    assert reply["ok"] == accepted, reply
    actual = git(checkout, "branch", "--show-current").strip()
    assert actual == (guard.branch if accepted else "unexpected" if case == "changed" else "")
    if case == "dirty":
        assert (checkout / "draft").read_text() == "keep"
    if accepted:
        assert not turn.resources
        await turn.binding_service.prepare(turn, key, existing=True)
        await guard.check(runtime.sandbox)
        async with db.session() as sql:
            assert not await interrupts.consume_decision(sql, row=row, decision="allow")


@requires_git
async def test_recovery_refuses_unsafe_targets(workspace):
    _, guard, checkout, runtime, _ = workspace
    git(checkout, "switch", "-c", "other")
    git(checkout, "commit", "--allow-empty", "-qm", "unique")
    with pytest.raises(WorkspaceMismatch, match="未包含"):
        await _inspect(guard, runtime.sandbox)
    git(checkout, "switch", "--detach", guard.base)
    other = checkout.parents[2] / "other"
    git(checkout, "worktree", "add", str(other), guard.branch)
    with pytest.raises(WorkspaceMismatch, match="占用"):
        await _inspect(guard, runtime.sandbox)
    git(other, "switch", "--detach")
    git(other, "branch", "-d", guard.branch)
    with pytest.raises(WorkspaceMismatch, match="不存在"):
        await _inspect(guard, runtime.sandbox)
