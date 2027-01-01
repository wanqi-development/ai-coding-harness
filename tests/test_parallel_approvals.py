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
from ai_coding_harness.agent.middleware.coder_source import CoderSourceMiddleware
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
from tests.git_repo import git, requires_git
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
    await _resume_parallel(tmp_path, monkeypatch, same_repo, order)


@requires_git
async def test_coder_source_parallel_resume_credentials_disconnect_and_audit(tmp_path, monkeypatch):
    await _resume_parallel(tmp_path, monkeypatch, False, "ba", verify_source=True)


async def _resume_parallel(tmp_path, monkeypatch, same_repo, order, *, verify_source=False):
    settings = Settings(_env_file=None, command_env_encryption_key="ab" * 32, sandbox_project_dir="/project")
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
        versions = {k: f"version-{k}" for k in paths}
        if verify_source:
            from ai_coding_harness.server.pr_workspace import check_source
            from tests.test_pr_source import make_source

            remote, checkout, guard, sandbox = make_source(
                tmp_path, external=True, task_id=5, repo_id=session.get_repository(first).repository_id,
            )
            git(remote, "commit", "--allow-empty", "-qm", "new PR head")
            tip = git(remote, "rev-parse", "HEAD").strip()
            versions[first] = tip
        opened = {"task_id": 5, "plan_id": None, "repositories": [
            {"session_repo_id": k, "repository_id": session.get_repository(k).repository_id,
             "worktree": paths[k], "prepared": True, "branch": "topic", "base_ref": "main",
             "pull_request_id": 17 if verify_source and k == first else None, "pr_state": "open"}
            for k in paths
        ]}

        async def run(graph_input, saved=None):
            turn = _context(db)
            turn.runtime.sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
            service = turn.binding_service
            if saved:
                turn = saved.restore_context(session, turn.runtime, message="resume")
                turn.binding_service = service
            turn.task_id, turn.opened_task = 5, opened

            async def bind(_manager, _db, _records, session, runtime, target):
                key = target.session_repo_id
                source = None
                if verify_source and key == first:
                    previous = tip if saved else guard.base
                    source = await check_source(sandbox, guard, tip, previous)
                    if not saved:
                        assert source.relation == "behind"
                        source = await check_source(sandbox, guard, tip, previous, advance_from=previous)
                        assert source.relation == "advanced"
                    else:
                        assert source.relation == "equal"
                    assert source.local == versions[key] == git(checkout, "rev-parse", "HEAD").strip()
                task = TaskContext(session.db_id, key, paths[key], task_id=5, branch="topic",
                                   operation="execute", source_sha=versions[key], base_ref="main",
                                   pull_request_id=17 if source else None, pr_number=7 if source else None)
                workspace = Workspace(runtime.sandbox, object(), task, {"base_commit": "a" * 40}, source=source)
                return session.for_repository(key), workspace

            service.snapshot = AsyncMock(return_value=opened)
            service._bind_fn = bind
            await CoderSourceMiddleware().abefore_agent({}, SimpleNamespace(context=turn))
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
                if verify_source and not saved:
                    assert turn.coder_sources == {(5, first): 17}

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
                assert checkpoint["source_sha"] == versions[key]
                assert row.continuation["text"] == str(executed)
                assert row.payload == original.payload and row.expires_at == original.expires_at
                await submit_choice(sql, row, "allow")
            response = await store.begin_resume(session, row.id, "allow")
            store, pauses = await run(Command(resume={row.graph_interrupt_id: response}), saved)
            await store.finish_resume(session, row.id)
            assert len(pauses) == 1 - index
        assert executed == [(call, keys[call]) for call in order]

        if verify_source:
            assert checkpoint["session_repo_id"] == first
            assert checkpoint.pop("repository_id") == guard.repository_id
            task = TaskContext(**checkpoint, repo_dir=guard.directory)
            await _credential_command(db, session.for_repository(first), task, store, settings, config, monkeypatch)


async def _credential_command(db, session, task, approvals, settings, config, monkeypatch):
    from unittest.mock import Mock

    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.prebuilt import ToolNode
    from opensandbox.exceptions import SandboxConnectionException

    from ai_coding_harness.agent.middleware.execution_audit import ExecutionAuditMiddleware
    from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
    from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
    from ai_coding_harness.observability.execution_audit import ExecutionRecorder
    from ai_coding_harness.sandbox.proxy import CommandOutcomeUnknown
    from ai_coding_harness.server.interrupts import delivery
    from ai_coding_harness.server.interrupts.handlers import HANDLERS
    from ai_coding_harness.server.interrupts.schema import CredentialSubmission, SubmissionContext
    from ai_coding_harness.tools.command_execute import build_execute_tool
    from tests.fake_redis import FakeRedis
    from tests.test_sandbox_proxy import FakeProvider, FakeSandbox, make_proxy

    secret = "synthetic-test-value"
    client, replacement = FakeSandbox("original"), FakeSandbox("replacement")
    provider = FakeProvider(reconnect_result=replacement)
    client.raise_on_run = SandboxConnectionException("response lost")
    client.run = AsyncMock(wraps=client.run)
    backend = OpenSandboxBackend(make_proxy(client, provider), cwd=task.repo_dir)
    credentials = TemporaryCredentials(FakeRedis(), settings)
    tool = build_execute_tool(
        backend=backend, sandbox_backend=backend, database=db, settings=settings, session_id=session.db_id,
        user_id=session.user_id, session_repo_id=task.session_repo_id, cwd=task.repo_dir,
        temporary_credentials=credentials,
    )
    audit = Mock(spec=ExecutionRecorder, terms=(), start_record=AsyncMock(return_value=1), finish_record=AsyncMock())
    monkeypatch.setattr("ai_coding_harness.agent.middleware.execution_audit.current_recorder", lambda: audit)
    node = ToolNode([tool], awrap_tool_call=ExecutionAuditMiddleware("coder").awrap_tool_call,
                    handle_tool_errors=False)
    graph = StateGraph(MessagesState).add_node("command", node).add_edge(START, "command").compile(
        checkpointer=InMemorySaver(),
    )
    turn = turn_context(task=task, session=session)
    request = AIMessage(content="", tool_calls=[{
        "name": "execute", "id": "verify", "args": {"command": "pytest", "required_env": ["TEST_TOKEN"]},
    }])
    await graph.ainvoke({"messages": [request]}, config, context=turn)
    pause, = (await graph.aget_state(config)).interrupts
    assert pause.value["kind"] == "command_environment" and not client.run_calls
    approval_id = pause.value["approval_id"]
    await approvals.bind_interrupt(session, approval_id, pause.id, message="verify", intent="coding",
                                   state={"task_context": task.checkpoint()})
    async with db.session() as sql:
        row = await interrupts.get_interrupt(sql, session_id=session.db_id, interrupt_id=approval_id)
        decision = await HANDLERS[row.kind].prepare(
            row, CredentialSubmission(mode="command", values={"TEST_TOKEN": secret}),
            SubmissionContext(sql, session.user_id, credentials),
        )
        await delivery.submit(sql, row, decision)
    response = await approvals.begin_resume(session, approval_id, decision.decision)
    with pytest.raises(CommandOutcomeUnknown):
        await graph.ainvoke(Command(resume={pause.id: response}), config, context=turn)
    await approvals.finish_resume(session, approval_id, failed=True)
    assert client.run_calls == ["pytest"] and not replacement.run_calls and not provider.reconnect_calls
    assert client.run.await_args.kwargs["envs"] == {"TEST_TOKEN": secret}
    record = audit.finish_record.await_args.kwargs
    assert record["status"] == "error" and "exit_code" not in record["detail"].get("output", {})
    assert secret not in str(audit.mock_calls)
    assert await credentials.read(credentials.submission_key(approval_id)) is None
