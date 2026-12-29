"""Resume individual Git approvals across fresh graphs, sessions and turn contexts."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.types import Command, Interrupt

from ai_coding_harness.agent.middleware import boundary
from ai_coding_harness.config import Settings
from ai_coding_harness.db.dao import interrupts
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.safety import git_approval
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.turn.approvals import ApprovalStore
from ai_coding_harness.server.turn.continuation import TurnContinuation
from ai_coding_harness.server.turn.graph_runner import TurnGraphRunner
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from tests.interrupt_helpers import submit_choice
from tests.postgres_database import postgres_dsn
from tests.test_work_tasks import _context, _database
from tests.turn_context import turn_context


async def test_repair_progress_uses_only_its_own_approval(monkeypatch):
    session = SimpleNamespace(get_repository=lambda key: SimpleNamespace(repository_id=key + 10))
    context = turn_context(session=session, task=TaskContext(1, 2, "/other", task_id=5))
    task = TaskContext(1, 3, "/repair", task_id=5, branch="topic", operation="repair")
    context.resources[5, 3] = session, Workspace(None, "repair-backend", task)
    context.approval_tasks["repair"] = task
    probe = AsyncMock(return_value=SimpleNamespace(head_ref="topic", head_sha="f" * 40))
    monkeypatch.setattr("ai_coding_harness.server.turn.local_repair.read_workspace_head", probe)
    store = SimpleNamespace(bind_interrupt=AsyncMock())
    runner = TurnGraphRunner(manager=None, approvals=store, records=None, usage=None, database=None)
    execution = SimpleNamespace(context=context, terms=())
    collector = SimpleNamespace(snapshot=lambda: SimpleNamespace(text="", parts=[], run_events=[]),
                                run_log=SimpleNamespace(usage_snapshot=dict))

    async def bind(approval_id):
        item = Interrupt({"kind": "git_approval", "approval_id": approval_id})
        await runner._bind_approval(execution, SimpleNamespace(collector=collector), item, {})
        return store.bind_interrupt.await_args.kwargs["state"]["task_context"]

    assert await bind("unbound") is None
    assert (await bind("repair"))["progress_sha"] == "f" * 40
    assert context.task.session_repo_id == 2
    with pytest.raises(RuntimeError, match="approval ID"):
        await bind(None)
    context.resources[5, 3] = session, Workspace(None, "different", context.task)
    with pytest.raises(ValueError, match="工作区已变化"):
        await bind("repair")
    probe.assert_awaited_once_with("repair-backend", "/repair")


@pytest.mark.parametrize("same_repo", [True, False])
@pytest.mark.parametrize("order", ["ab", "ba"])
async def test_resume_parallel_approvals(tmp_path, monkeypatch, same_repo, order):
    settings = Settings(_env_file=None)
    config = {"configurable": {"thread_id": "parallel"}}
    manager = SimpleNamespace(thread_id=lambda _: "parallel")
    executed = []

    async def fingerprint(ctx, risk):
        return ctx.repo_dir

    monkeypatch.setattr(git_approval, "_snapshot", AsyncMock(side_effect=lambda *a, **kw: {}))
    monkeypatch.setattr(git_approval, "workspace_fingerprint", fingerprint)
    monkeypatch.setattr(boundary, "workspace_fingerprint", fingerprint)
    monkeypatch.setattr(boundary, "reconcile_git", AsyncMock(return_value={"latest_commit_sha": "c" * 40}))

    async with _database(tmp_path) as (db, _):
        session = db.owner
        async with db.session() as sql:
            await add_binding(sql, session_id=session.db_id, platform="gitee", owner="owner",
                              name="second", url="https://gitee.com/owner/second")
            session.set_repositories(await list_bindings(sql, session.db_id))
        first, second = session.repositories
        keys = {"a": first, "b": first if same_repo else second}
        paths = {k: f"{settings.sandbox_project_dir}/tasks/5/{v.repository_id}" for k, v in session.repositories.items()}
        opened = {"task_id": 5, "repositories": [{"session_repo_id": k, "worktree": paths[k]} for k in paths]}

        async def run(graph_input, saved=None):
            turn = _context(db)
            turn.runtime.sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
            service = turn.binding_service
            if saved:
                turn = saved.restore_context(session, turn.runtime, message="resume")
                turn.binding_service = service
            turn.task_id, turn.opened_task = 5, opened

            async def prepare(turn, key, **kwargs):
                task = TaskContext(session.db_id, key, paths[key], task_id=5, branch="topic",
                                   operation="execute", source_sha=f"version-{key}")
                workspace = Workspace(turn.runtime.sandbox, object(), task, {"base_commit": "a" * 40})
                turn.resources.setdefault((5, key), (session.for_repository(key), workspace))
                return 5, key

            service.prepare = prepare
            middleware = boundary.BoundaryMiddleware(policy_for("coder"), settings=settings, database=db)
            builder = StateGraph(MessagesState)

            def node(call_id):
                async def execute(state):
                    key = keys[call_id]
                    request = ToolCallRequest(
                        tool_call={"name": "execute", "id": call_id,
                                   "args": {"command": "git reset --hard", "session_repo_id": key}},
                        tool=None, state=state, runtime=SimpleNamespace(context=turn),
                    )

                    async def handler(_):
                        executed.append((call_id, turn.task.session_repo_id))
                        return ToolMessage(content="ok", tool_call_id=call_id)

                    result = await middleware.awrap_tool_call(request, handler)
                    assert result.status == "success", result.content
                    return {"messages": [result]}
                return execute

            for call_id in keys:
                builder.add_node(call_id, node(call_id))
                builder.add_edge(START, call_id)
            async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as saver:
                if not saved:
                    await saver.setup()
                graph = builder.compile(checkpointer=saver)
                stream = await graph.astream_events(graph_input, config, context=turn, version="v3")
                async for _ in stream:
                    pass
                pauses = await stream.interrupts()

            store = ApprovalStore(settings=settings, database=db, manager=manager)
            runner = TurnGraphRunner(manager=manager, approvals=store, records=None, usage=None, database=db)
            collector = SimpleNamespace(
                snapshot=lambda: SimpleNamespace(text=str(executed), parts=[], run_events=[]),
                run_log=SimpleNamespace(usage_snapshot=dict),
            )
            for pause in pauses:
                await runner._bind_approval(SimpleNamespace(context=turn, terms=()), SimpleNamespace(collector=collector),
                                            pause, {"message": "run", "intent": "coding"})
            return store, pauses

        store, pauses = await run({"messages": []})
        assert len(pauses) == 2 and not executed
        async with db.session() as sql:
            rows = await interrupts.list_open_interrupts(sql, session_id=session.db_id)
            by_call = {row.tool_call_id: row for row in rows}
        assert set(by_call) == {"a", "b"}
        for index, call in enumerate(order):
            original = by_call[call]
            async with db.session() as sql:
                row = await interrupts.get_interrupt(sql, session_id=session.db_id, interrupt_id=original.id)
                saved = TurnContinuation.from_details(row.continuation)
                checkpoint = saved.workspace_checkpoint()
                key = keys[call]
                assert checkpoint["session_repo_id"] == key
                assert checkpoint["repository_id"] == session.get_repository(key).repository_id
                assert checkpoint["source_sha"] == f"version-{key}"
                assert row.continuation["text"] == str(executed)
                assert row.payload == original.payload and row.expires_at == original.expires_at
                await submit_choice(sql, row, "allow")
            response = await store.begin_resume(session, row.id, "allow")
            store, pauses = await run(Command(resume={row.graph_interrupt_id: response}), saved)
            await store.finish_resume(session, row.id)
            assert len(pauses) == 1 - index
        assert executed == [(call, keys[call]) for call in order]
