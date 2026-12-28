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
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.test_turn_context_middleware import _Recorder
from tests.turn_context import turn_context


def _setup(monkeypatch):
    session = SimpleNamespace(db_id=1, user_id=2, target_binding=None, repo=None)
    context = turn_context(session=session)

    async def opened(manager, database, session, target, turn):
        turn.task_id = target["task_id"]
        turn.opened_task = {"task_id": turn.task_id, "plan_id": 7, "repositories": []}
        return turn.opened_task

    bind = AsyncMock(side_effect=opened)
    monkeypatch.setattr("ai_coding_harness.server.turn.binding_service.open_task", bind)
    context.binding_service = WorkspaceBindingService(manager=None, database=None, records=None)
    return context, bind


@pytest.mark.parametrize("mixed", [True, False])
async def test_compiled_agent_dispatch(mixed, monkeypatch):
    context, bind = _setup(monkeypatch)
    dispatched = []

    class Probe(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            dispatched.append(request.tool_call["name"])
            return await handler(request)

    @tool
    def probe() -> str:
        """Probe project identity."""
        return str(context.task_id)

    class Script(_Recorder):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if messages[-1].type == "human":
                calls = [{"name": "openWorkTask", "id": "bind", "args": {
                    "target": {"task_id": 5},
                }}]
                if mixed:
                    calls.append({"name": "probe", "args": {}, "id": "other"})
            elif not mixed and messages[-1].type == "tool" and messages[-1].tool_call_id == "bind":
                calls = [{"name": "probe", "args": {}, "id": "other"}]
            else:
                return super()._generate(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=calls))])

    tools = build_work_task_tools(WorkTaskContext(None, context.session))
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
        assert outputs[-1].content == "5" and context.workspace is None
        assert "bind" in context.binding_receipts
        assert context.opened_task["plan_id"] == 7 and context.plan.confirmed_plan_id is None
        bind.assert_awaited_once()


def test_structured_call_rejects_legacy_override():
    from pydantic import ValidationError

    from ai_coding_harness.tools.work_task import OpenWorkTaskArgs

    for name in ("relation", "operation", "action", "change_kind"):
        with pytest.raises(ValidationError):
            OpenWorkTaskArgs.model_validate({"target": {"task_id": 5}, name: "execute"})


async def test_duplicate_call_and_conflicts(monkeypatch):
    context, bind = _setup(monkeypatch)
    run = context.binding_service.bind_tool
    args = {"target": {"task_id": 5}}
    first, second = await asyncio.gather(*(run(context, args, call_id="a", terms=()) for _ in range(2)))
    assert first == second and json.loads(first)["task_id"] == 5
    result = await run(context, {"target": {"task_id": 6}}, call_id="a", terms=())
    assert json.loads(result)["code"] == "TARGET_MISMATCH"
    assert context.task_id == 5
    bind.assert_awaited_once()


@pytest.mark.parametrize("choice", ["allow", "deny"])
async def test_direct_binding_then_real_interrupt_rebuild(choice, monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    from ai_coding_harness.server.turn.continuation import TurnContinuation

    context, bind = _setup(monkeypatch)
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
                    "target": {"task_id": 5},
                }}
            elif messages[-1].type == "tool" and messages[-1].tool_call_id == "bind":
                call = {"name": "approve", "id": "approval-call", "args": {}}
            else:
                return super()._generate(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))])

    def graph():
        return build_agent(
            model=Script(), backend=None,
            tools=[*build_work_task_tools(WorkTaskContext(None, base_session)), approve],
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
    bind.assert_awaited_once()
    assert resumed.task_id == 5 and resumed.workspace is None
    assert "bind" in resumed.binding_receipts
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


async def test_real_graph_routes_parallel_commands_and_restores_base(tmp_path):
    from langgraph.store.memory import InMemoryStore

    from ai_coding_harness.backends.composite import build_composite_backend
    from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
    from ai_coding_harness.config import Settings
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
    from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
    from ai_coding_harness.session.workspace import WorkspaceManager
    from ai_coding_harness.tools.command_execute import build_execute_tool
    from tests.test_work_tasks import _context, _database, _invoke

    async with _database(tmp_path) as (db, uid):
        async with db.session() as sql:
            await add_binding(sql, session_id=db.owner.db_id, platform="gitee", owner="owner",
                              name="api", url="https://gitee.com/owner/api")
            db.owner.set_repositories(await list_bindings(sql, db.owner.db_id))
        settings = Settings(_env_file=None)
        store = InMemoryStore()
        executed = []

        async def run(command, **kwargs):
            if command == "pwd":
                await asyncio.sleep(0)
                executed.append(kwargs.get("cwd"))
                output = kwargs.get("cwd", "")
            else:
                output = "main\n" + "a" * 40
            return SimpleNamespace(exit_code=0, stdout=output, stderr="")

        sandbox = SimpleNamespace(id="s", generation=0, run=run)
        backend = OpenSandboxBackend(sandbox, cwd=settings.sandbox_project_dir)
        runtime = SandboxRuntime(sandbox, build_composite_backend(backend, store, settings.memories_prefix))
        manager = SimpleNamespace(workspaces=WorkspaceManager(settings=settings, database=db, store=store, safety=None))
        turn = _context(db, manager)
        turn.runtime = runtime
        turn.base_workspace = db.owner, runtime
        keys = list(db.owner.repositories)
        opened = await _invoke(db, turn, "openWorkTask", target={
            "document": {"session_repo_ids": keys, "requirement": "update both docs"},
        })

        class Script(_Recorder):
            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                if messages[-1].type != "human":
                    return super()._generate(messages)
                calls = [{"id": str(k), "name": "execute", "args": {"command": "pwd", "session_repo_id": k}}
                         for k in keys]
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=calls))])

        execute = build_execute_tool(
            database=db, backend=runtime.backend, sandbox_backend=backend, settings=settings,
            session_id=db.owner.db_id, user_id=uid, session_repo_id=None, cwd=settings.sandbox_project_dir,
        )
        graph = build_agent(
            model=Script(), backend=runtime.backend, tools=[execute], store=store, checkpointer=None,
            system_prompt="test", middleware=[BoundaryMiddleware(policy_for("coder", settings), settings=settings)],
        )
        result = await graph.ainvoke({"messages": [("user", "parallel")]}, context=turn)
        replies = {m.tool_call_id: m.content for m in result["messages"] if isinstance(m, ToolMessage)}
        assert set(executed) == {r["worktree"] for r in opened["repositories"]}, replies
        for row in opened["repositories"]:
            assert row["worktree"] in replies[str(row["session_repo_id"])]
        assert turn.session is db.owner and turn.runtime is runtime and turn.task is None
