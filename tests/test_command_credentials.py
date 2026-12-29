import asyncio
import json
import logging
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command

from ai_coding_harness.agent.middleware import boundary
from ai_coding_harness.api.routes import command_environment, repository_catalog, sessions
from ai_coding_harness.api.routes import interrupts as interrupt_routes
from ai_coding_harness.backends.composite import build_composite_backend
from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import list_bindings
from ai_coding_harness.db.models import User
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.observability.logging import _TraceIdFilter
from ai_coding_harness.safety import git_approval
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.sandbox.types import CommandResult
from ai_coding_harness.server.agent_worker import AgentWorker
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.interrupts import delivery
from ai_coding_harness.server.interrupts import service as interrupts
from ai_coding_harness.server.run_queue import RedisRunQueue
from ai_coding_harness.server.session_loader import load_worker_session
from ai_coding_harness.server.turn.approvals import ApprovalStore
from ai_coding_harness.server.turn.resume import ResumeTurn
from ai_coding_harness.server.worker_runs import WorkerRunHub
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.command_execute import build_execute_tool
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.fake_redis import FakeRedis
from tests.interrupt_helpers import submit_choice
from tests.memory_run_store import MemoryRunBuffer, MemoryRunLock
from tests.postgres_database import PostgresTestDatabase, postgres_dsn, postgres_url
from tests.test_distributed_runs import _Redis as StreamRedis


class SharedRedis(FakeRedis):
    def __init__(self):
        super().__init__()
        self.streams = StreamRedis()
        self.reclaim = []

    async def eval(self, script, count, stream, marker, dedup, payload, ttl, *args):
        if "XACK" in script:
            await self.xack(stream, payload, ttl)
            if await self.get(marker) == args[0]:
                await self.delete(marker, dedup)
            return
        if await self.exists(dedup):
            return 1
        if await self.exists(marker):
            return 0
        await self.xadd(stream, {"job": payload})
        await self.set(marker, json.loads(payload)["execution_id"], ex=ttl)
        await self.set(dedup, "1", ex=ttl)
        return 1

    async def xadd(self, stream, fields):
        return await self.streams.xadd(stream, fields)

    async def xgroup_create(self, *args, **kwargs):
        return await self.streams.xgroup_create(*args, **kwargs)

    async def xautoclaim(self, *args, **kwargs):
        messages, self.reclaim = self.reclaim, []
        return ['0-0', messages]

    async def xreadgroup(self, *args, **kwargs):
        return await self.streams.xreadgroup(*args, **kwargs)

    async def xack(self, *args, **kwargs):
        return await self.streams.xack(*args, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "command", "task", "expired", "task-expired-while-paused", "consumed-before-restart", "request-timeout",
    "all-optional-omitted", "mixed-optional-omitted", "required-omitted", "git-then-env",
])
async def test_credentials_are_submitted_once_and_restored_by_replacement_worker(tmp_path, caplog, mode, monkeypatch):
    settings = Settings(
        _env_file=None, command_env_encryption_key="ab" * 32, verify_repo_access=False,
        database_url=postgres_url(),
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    redis = SharedRedis()
    secret = "synthetic-temporary-credential"
    replacement_secret = "must-not-overwrite-the-first-submission"
    buffer = MemoryRunBuffer()
    lock = MemoryRunLock()
    checkpoints = AsyncExitStack()
    checkpoint_path = postgres_dsn()
    checkpointer = await checkpoints.enter_async_context(AsyncPostgresSaver.from_conn_string(checkpoint_path))
    await checkpointer.setup()
    repo_secret = "synthetic-web-repository-credential"
    primary_secret = "synthetic-api-repository-credential"
    scoped_secret = "synthetic-session-web-override"
    shared_secret = "synthetic-session-fallback-credential"
    ignored_session_secret = "synthetic-session-value-overridden-by-repository"
    credentials = (secret, replacement_secret, repo_secret, primary_secret, scoped_secret, shared_secret, ignored_session_secret)
    all_optional = mode == "all-optional-omitted"
    mixed = mode in {"mixed-optional-omitted", "required-omitted"}
    submitted = {} if all_optional else {"TEST_TOKEN": secret}

    async def run(command, *, timeout, cwd, envs):
        logging.getLogger("opensandbox.adapters.command_adapter").warning("sandbox diagnostic: %r", envs)
        return CommandResult(0, envs.get("TEST_TOKEN", ""), envs["CONFIG_TOKEN"] + envs["SHARED_FLAG"], "")

    sandbox = SimpleNamespace(run=AsyncMock(side_effect=run))
    opening_cwd = "/worktree/web"
    backend = OpenSandboxBackend(sandbox, cwd=opening_cwd)
    composite = build_composite_backend(backend, None)
    manager = object.__new__(SessionManager)
    manager._db = database
    manager._settings = settings
    manager.start_provisioning = lambda _session: None

    gateway_queue = RedisRunQueue(redis, prefix=settings.redis_prefix)
    gateway = GatewayRunHub(queue=gateway_queue, buffer=buffer, lock=lock)
    app = FastAPI()
    app.state.database, app.state.settings, app.state.runs, app.state.redis = database, settings, gateway, redis
    app.state.manager = manager
    app.include_router(repository_catalog.router)
    app.include_router(sessions.router)
    app.include_router(command_environment.router)
    app.include_router(interrupt_routes.router)

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.auth_user = SimpleNamespace(id=int(request.headers.get("x-test-user", "1")))
        return await call_next(request)

    log_filter = _TraceIdFilter()
    caplog.handler.addFilter(log_filter)
    try:
        async with database.session() as db:
            db.add_all([User(id=1, username="owner"), User(id=2, username="outsider")])

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            catalog = "/me/repositories"
            api = await client.post(catalog, json={
                "url": "https://github.com/team/api",
                "environment": [{"name": "CONFIG_TOKEN", "value": primary_secret}],
            })
            web = await client.post(catalog, json={"url": "https://github.com/team/web"})
            assert api.status_code == web.status_code == 201
            web_repo_id = web.json()["repository_id"]
            saved = await client.put(f"{catalog}/{web_repo_id}/environment/CONFIG_TOKEN", json={"value": repo_secret})
            assert saved.status_code == 200 and repo_secret not in saved.text
            created = await client.post("/sessions", json={
                "repositories": [{"repository_id": api.json()["repository_id"]}],
            })
            assert created.status_code == 200
            public_id = created.json()["session_id"]
            bound = await client.post(f"/sessions/{public_id}/repositories", json={
                "repository_id": web_repo_id,
            })
            assert bound.status_code == 201 and {item["repository_id"] for item in bound.json()} == {api.json()["repository_id"], web_repo_id}
            for name, value in (("CONFIG_TOKEN", ignored_session_secret), ("SHARED_FLAG", shared_secret)):
                saved = await client.put(f"/sessions/{public_id}/environment/{name}", json={"value": value})
                assert saved.status_code == 200 and value not in saved.text
            web_binding_id = next(item["id"] for item in bound.json() if item["repository_id"] == web_repo_id)
            params = {"session_repository_id": web_binding_id}
            env_path = f"/sessions/{public_id}/environment"
            saved = await client.put(f"{env_path}/CONFIG_TOKEN", params=params, json={"value": scoped_secret})
            assert saved.status_code == 200 and scoped_secret not in saved.text
            assert [item["name"] for item in (await client.get(env_path, params=params)).json()] == ["CONFIG_TOKEN"]
            assert {item["name"] for item in (await client.get(env_path)).json()} == {"CONFIG_TOKEN", "SHARED_FLAG"}
            other = await client.post("/sessions", json={
                "repositories": [{"repository_id": api.json()["repository_id"]}],
            })
            other_id = other.json()["session_id"]
            denied = await client.put(f"/sessions/{other_id}/environment/CONFIG_TOKEN",
                                      params=params, json={"value": replacement_secret})
            assert denied.status_code == 404

        async def load_session(public_id):
            return await load_worker_session(
                settings=settings, database=database, cache=None, public_id=public_id,
            )

        session = await load_session(public_id)
        assert session is not None
        async with database.session() as db:
            primary, binding = await list_bindings(db, session.db_id)
            from ai_coding_harness.db.models import Plan, PlanRepository

            db.add(Plan(id=17, session_id=session.db_id, content="test", format_version=2, status="executing"))
            await db.flush()
            db.add(PlanRepository(plan_id=17, session_repo_id=binding.id, position=1))
            task = await dao.create_work_task(
                db, session=session, session_repo_id=binding.id, plan_id=17, branch="feature/test", base_ref="main",
                title="test", requirement_summary="test",
            )
            # The replacement worker resumes an already prepared task checkout.
            task.repositories[0].base_commit = "a" * 40
            task.repositories[0].prepared = True
            task_id = task.id

        restore_config = {"configurable": {"thread_id": session.public_id}}
        from tests.turn_context import tool_config, turn_context

        initial_context = turn_context(
            task=TaskContext(session.db_id, binding.id, opening_cwd, task_id=task_id), session=session,
        )
        input_config = restore_config
        git_then_env = mode == "git-then-env"
        wrapper = None
        if git_then_env:
            monkeypatch.setattr(boundary.TaskGit, "bound", lambda *_: SimpleNamespace(check=AsyncMock()))
            monkeypatch.setattr(boundary, "reconcile_git", AsyncMock(return_value={"latest_commit_sha": "a" * 40}))
            monkeypatch.setattr(git_approval, "_snapshot", AsyncMock(return_value={}))
            fingerprint = AsyncMock(return_value="unchanged")
            monkeypatch.setattr(git_approval, "workspace_fingerprint", fingerprint)
            monkeypatch.setattr(boundary, "workspace_fingerprint", fingerprint)
            wrapper = boundary.BoundaryMiddleware(
                policy_for("coder"),
                approval=git_approval.GitApprovalContext(database, session.db_id, opening_cwd, backend),
            ).awrap_tool_call

        def graph(target=binding):
            cwd = opening_cwd if target.id == binding.id else "/worktree/api"
            store = TemporaryCredentials(redis, settings)
            tool = build_execute_tool(
                backend=composite, sandbox_backend=backend, database=database, settings=settings,
                session_id=session.db_id, user_id=1, session_repo_id=target.id,
                cwd=cwd, temporary_credentials=store,
            )
            return StateGraph(MessagesState).add_node("tools", ToolNode([tool], awrap_tool_call=wrapper)).add_edge(
                START, "tools",
            ).compile(checkpointer=checkpointer)

        names = ["TEST_TOKEN", "CONFIG_TOKEN", "SHARED_FLAG"]
        if mode == "task-expired-while-paused":
            names.append("AUX_TOKEN")
            store = TemporaryCredentials(redis, settings)
            task_key = store.task_key(1, session.db_id, binding.repository_id, task_id)
            await store.update_task(task_key, {"AUX_TOKEN": "synthetic-auxiliary-task-token"})
            await redis.expire(task_key, 15)

        hint = {"description": "集成测试令牌", "example": "example-test-token"}
        requested_hints = {"TEST_TOKEN": {**hint, "optional": True} if all_optional else hint}
        if mixed:
            names.append("OPTIONAL_REGION")
            requested_hints["OPTIONAL_REGION"] = {"optional": True}
        request = AIMessage(content="", tool_calls=[{
            "name": "execute", "id": "call-1", "args": {
                "command": "git reset --hard" if git_then_env else "pytest", "required_env": names,
                "env_hints": {**requested_hints, "CONFIG_TOKEN": hint, "UNDECLARED": hint},
            },
        }])
        original_graph = graph()
        await original_graph.ainvoke({"messages": [request]}, input_config, context=initial_context)
        pending, = (await original_graph.aget_state(restore_config)).interrupts
        if git_then_env:
            assert pending.value["kind"] == "git_approval"
            git_id = pending.value["approval_id"]
            approvals = ApprovalStore(settings=settings, database=database, manager=manager)
            await approvals.bind_interrupt(session, git_id, pending.id, message="run tests", intent="coding")
            async with database.session() as db:
                git_row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=git_id)
                await submit_choice(db, git_row, "allow")
            decision = await approvals.begin_resume(session, git_id, "allow")
            await original_graph.ainvoke(Command(resume={pending.id: decision}), input_config, context=initial_context)
            await approvals.finish_resume(session, git_id)
            async with database.session() as db:
                git_row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=git_id)
                assert git_row.status == "completed" and git_row.consumed_at
                consumed_at = git_row.consumed_at
            pending, = (await original_graph.aget_state(restore_config)).interrupts
        assert pending.value["kind"] == "command_environment"
        approval_id = pending.value["approval_id"]
        sandbox.run.assert_not_awaited()

        original_runtime = SandboxRuntime(sandbox=sandbox, backend=composite)
        manager.ensure_runtime = AsyncMock(return_value=original_runtime)

        async def prepare_plan(_session, runtime, plan_id, *, expected_binding, resume_approval):
            assert (plan_id, expected_binding, resume_approval) == (17, binding.id, True)
            return _session, Workspace(
                runtime.sandbox, runtime.backend, TaskContext(
                    _session.db_id, expected_binding, opening_cwd, plan_id=plan_id, branch="feature/test", base_ref="main",
                ),
            )

        manager.workspaces = SimpleNamespace(prepare_plan=prepare_plan)
        manager.get_agent = lambda runtime, *_: graph(next(
            target for target in (primary, binding) if target.id == runtime.task.session_repo_id
        ))
        approvals = ApprovalStore(settings=settings, database=database, manager=manager)
        continuation = {"task_context": TaskContext(
            session.db_id, binding.id, opening_cwd, task_id=task_id, plan_id=17,
            branch="feature/test", base_ref="main", operation="execute",
        ).checkpoint()}
        payload = await approvals.bind_interrupt(
            session, approval_id, pending.id, message="run tests", intent="coding", state=continuation,
        )
        assert payload["details"] == {
            "missing_env": list(requested_hints), "task_available": True, "env_hints": requested_hints,
        }
        del original_graph
        await checkpoints.aclose()
        checkpointer = await checkpoints.enter_async_context(AsyncPostgresSaver.from_conn_string(checkpoint_path))
        await checkpointer.setup()

        url = f"/sessions/{session.public_id}/interrupts/{approval_id}/resume"
        submission_mode = "task" if mode == "task" else "command"
        timed_out = mode == "request-timeout"
        temp = TemporaryCredentials(redis, settings)
        input_key = temp.submission_key(approval_id)
        app.state.service = SimpleNamespace(pending_interrupt=approvals.pending)
        if timed_out:
            async with database.session() as db:
                row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id)
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            pending_url = f"/sessions/{session.public_id}/interrupts/pending"
            assert (await client.get(pending_url, headers={"x-test-user": "2"})).status_code == 404
            info = (await client.get(pending_url)).json()
            assert info["interrupt_id"] == approval_id and info["kind"] == "command_environment"
            assert "approval_id" not in info and "continuation" not in info
            invalid = await client.post(url, json={"choice": "deny", "mode": "command", "values": {"X": secret}})
            assert invalid.status_code == 422 and secret not in invalid.text
            rejected = await client.post(url, headers={"x-test-user": "2"},
                                         json={"mode": submission_mode, "values": {"TEST_TOKEN": secret}})
            assert rejected.status_code == 404 and secret not in rejected.text
            if mode == "required-omitted":
                for omitted in ({}, {"OPTIONAL_REGION": "fictional-region"}):
                    rejected = await client.post(url, json={"mode": submission_mode, "values": omitted})
                    assert rejected.status_code == 422 and "必填" in rejected.json()["detail"]
                assert await redis.get(input_key) is None and redis.streams.stream == []
                sandbox.run.assert_not_awaited()
            initial = await client.post(url, json={"mode": submission_mode, "values": submitted})
            if not timed_out:
                duplicate = await client.post(url, json={"mode": submission_mode, "values": {"TEST_TOKEN": replacement_secret}})
                assert initial.status_code == duplicate.status_code == 200
                assert initial.json() == duplicate.json()
                assert initial.json()["run_id"] == info["run_id"]
                assert initial.json()["execution_id"] != info["execution_id"]
                assert secret not in initial.text
                submitted_info = (await client.get(pending_url)).json()
                assert submitted_info["resume_execution_id"] == initial.json()["execution_id"]
        if timed_out:
            assert initial.status_code == 410
            assert await redis.get(input_key) is None
            assert redis.streams.stream == []
            await delivery.sweep(database, gateway)
        else:
            assert secret not in await redis.get(input_key)
        assert len(redis.streams.stream) == 1
        stream_payload = redis.streams.stream[0][1]["job"]
        assert all(value not in stream_payload for value in credentials)
        queued = json.loads(stream_payload)
        assert (queued["kind"], queued["interrupt_id"], queued["decision"]) == (
            "resume", approval_id, "expired" if timed_out else f"provide:{approval_id}",
        )
        assert "message" not in queued and queued["run_id"] != queued["execution_id"]
        if not timed_out:
            assert initial.json()["execution_id"] == queued["execution_id"]
            assert initial.json()["run_id"] == queued["run_id"]
        if mode == "expired":
            redis.advance(settings.command_credential_ttl_seconds)

        restored_tasks = []

        async def execute(context, *_args, graph_input, agent, **_kwargs):
            loaded, runtime = context.session, context.runtime
            assert loaded.db_id == session.db_id and runtime.task.session_repo_id == binding.id
            assert runtime.task.task_id == task_id
            assert runtime.task.plan_id == 17
            if mode != "consumed-before-restart":
                assert runtime.task.operation == "execute"
            restored_tasks.append(runtime.task)
            resume_payload = graph_input.resume[pending.id]
            assert resume_payload == (
                {"approval_id": approval_id, "choice": "expired"} if timed_out else
                {"approval_id": approval_id, "choice": "provide", "credential_ref": approval_id}
            )
            config = {"configurable": {"thread_id": session.public_id}}
            result = await agent.ainvoke(graph_input, config, context=context)
            interrupts = (await agent.aget_state(config)).interrupts
            if interrupts:
                item, = interrupts
                approval = await resumed_approvals.bind_interrupt(
                    session, item.value["approval_id"], item.id, message="run tests", intent="coding",
                    state=continuation,
                )
                yield {"type": "approval", "approval": approval}
                yield {"type": "done", "paused": True}
            else:
                if timed_out:
                    retry = request.model_copy(update={"tool_calls": [{
                        **request.tool_calls[0], "id": "call-after-timeout",
                    }]})
                    retried = await agent.ainvoke({"messages": [retry]}, config, context=context)
                    assert "本轮已停止等待凭证" in retried["messages"][-1].content
                    assert not (await agent.aget_state(config)).interrupts
                yield {"type": "ai", "content": result["messages"][-1].content}

        resumed_approvals = ApprovalStore(settings=settings, database=database, manager=manager)
        flow = ResumeTurn(
            settings=settings, database=database, manager=manager, approvals=resumed_approvals,
            records=None, executor=SimpleNamespace(execute=execute),
        )
        service = SimpleNamespace(resume_interrupt=flow.resume)
        hub = WorkerRunHub(service, buffer=buffer, lock=lock)
        # The old worker claimed the job but died before resuming the graph.
        old_job = await gateway_queue.claim(consumer="old-worker")
        assert old_job is not None
        redis.reclaim = [(old_job.message_id, {"job": stream_payload})]
        if mode == "consumed-before-restart":
            async with database.session() as db:
                row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id, lock=True)
                await interrupts.begin_resume(db, row=row, choice=f"provide:{approval_id}")
                assert await interrupts.consume_decision(db, row=row, decision="provide")
        redis.advance(91)
        replacement_queue = RedisRunQueue(redis, prefix=settings.redis_prefix)
        worker = AgentWorker(settings=settings, runs=hub, queue=replacement_queue, database=database,
                             session_loader=load_session)
        job = await replacement_queue.claim(consumer=worker.consumer)
        assert job is not None and job.reclaimed
        assert (job.run_id, job.execution_id) == (queued["run_id"], queued["execution_id"])
        await worker._execute(job, asyncio.Semaphore(0))

        if timed_out:
            sandbox.run.assert_not_awaited()
            frames = [frame async for _, frame in gateway.subscribe(session.public_id, run_id=job.execution_id)]
            assert any("等待凭证 TEST_TOKEN 超时" in str(frame) for frame in frames)
            assert frames[-1]["type"] == "done" and not frames[-1].get("paused")
            assert await resumed_approvals.pending(session) is None
            async with database.session() as db:
                row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id)
                assert row.resume_execution_id == job.execution_id
            await hub.shutdown()
            return
        if mode == "consumed-before-restart":
            sandbox.run.assert_not_awaited()
            frames = [frame async for _, frame in gateway.subscribe(session.public_id, run_id=job.execution_id)]
            assert any("请核对结果" in str(frame) for frame in frames)
            assert await redis.get(input_key) is None
            await hub.shutdown()
            return
        if mode in {"expired", "task-expired-while-paused"}:
            sandbox.run.assert_not_awaited()
            fresh = await resumed_approvals.pending(session)
            assert fresh["approval_id"] != approval_id
            async with database.session() as db:
                first = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id)
                next_request = await interrupts.get_request(
                    db, session_id=session.db_id, interrupt_id=fresh["approval_id"],
                )
                assert first.run_id == next_request.run_id
                assert first.resume_execution_id == next_request.execution_id == job.execution_id
                assert first.execution_id != next_request.execution_id
            assert await redis.get(input_key) is None
            expected = ["TEST_TOKEN", "AUX_TOKEN"] if mode == "task-expired-while-paused" else ["TEST_TOKEN"]
            assert fresh["details"]["missing_env"] == expected
            await hub.shutdown()
            return
        sandbox.run.assert_awaited_once()
        if git_then_env:
            assert sandbox.run.await_args.args[0] == "git reset --hard"
            async with database.session() as db:
                git_row = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=git_id)
                assert git_row.status == "completed" and git_row.consumed_at == consumed_at
        assert sandbox.run.await_args.kwargs["cwd"] == opening_cwd
        assert sandbox.run.await_args.kwargs["envs"] == {
            **submitted, "CONFIG_TOKEN": scoped_secret, "SHARED_FLAG": shared_secret,
        }
        assert await redis.get(input_key) is None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            after_run = await client.post(url, json={"mode": submission_mode, "values": {"TEST_TOKEN": replacement_secret}})
        assert after_run.status_code == 200 and after_run.json()["execution_id"] == job.execution_id
        assert redis.streams.stream == [] and await redis.get(input_key) is None
        checkpoint = repr(await checkpointer.aget_tuple(restore_config))
        frames = repr([frame async for _, frame in gateway.subscribe(session.public_id, run_id=job.execution_id)])
        assert "sandbox diagnostic" in caplog.text and "[已脱敏]" in caplog.text and "[已脱敏]" in frames
        assert all(value not in artifact for artifact in (checkpoint, frames, caplog.text) for value in credentials)
        async with database.session() as db:
            approval = await interrupts.get_request(db, session_id=session.db_id, interrupt_id=approval_id)
            assert approval.status == "completed" and approval.consumed_at and approval.completed_at
        task_key = temp.task_key(1, session.db_id, binding.repository_id, task_id)
        if mode == "task":
            assert await temp.read(task_key) == {"TEST_TOKEN": secret}
            sandbox.run.reset_mock()
            again = request.model_copy(update={"tool_calls": [{
                "name": "execute", "id": "call-2", "args": {"command": "pytest", "required_env": ["TEST_TOKEN", "CONFIG_TOKEN", "SHARED_FLAG"]},
            }]})
            other_graph = graph()
            await other_graph.ainvoke({"messages": [again]}, input_config, context=initial_context)
            sandbox.run.assert_awaited_once()
            assert sandbox.run.await_args.kwargs["envs"]["TEST_TOKEN"] == secret
            # Even using the same task ID, the other repository must request its own TEST_TOKEN.
            other = again.model_copy(update={"tool_calls": [{
                **again.tool_calls[0], "id": "call-other-repository",
            }]})
            other_context = turn_context(
                task=TaskContext(session.db_id, primary.id, "/worktree/api", task_id=task_id),
                session=session.for_repository(primary.id),
            )
            await other_graph.ainvoke({"messages": [other]}, input_config, context=other_context)
            sandbox.run.assert_awaited_once()
            other_interrupt, = (await other_graph.aget_state(restore_config)).interrupts
            other_payload = other_interrupt.value
            async with database.session() as db:
                other_request = await interrupts.get_request(
                    db, session_id=session.db_id, interrupt_id=other_payload["approval_id"],
                )
                assert interrupts.details_for(other_request)["missing_env"] == ["TEST_TOKEN"]
                assert not interrupts.details_for(other_request)["task_available"]
                # Settle the independent credential probe and plan before closing the task.
                await interrupts.finish_request(db, row=other_request, failed=True)
                (await db.get(Plan, 17)).status = "done"
            redis.advance(settings.task_credential_ttl_seconds)
            assert await redis.get(task_key) is None
            await temp.update_task(task_key, {"TEST_TOKEN": secret})
            task_tools = build_work_task_tools(WorkTaskContext(
                database, session,
                temporary_credentials=temp,
            ))
            update_task = next(tool for tool in task_tools if tool.name == "closeWorkTask")
            active = turn_context(task=restored_tasks[-1], session=session)
            closed = await update_task.ainvoke(
                {"task_id": task_id, "reason": "用户确认关闭"}, config=tool_config(active),
            )
            assert json.loads(closed).get("status") == "closed", closed
        assert await redis.get(task_key) is None

        # A repeated stream delivery after the command is consumed cannot execute it again.
        before = sandbox.run.await_count
        await worker._execute(job, asyncio.Semaphore(0))
        assert sandbox.run.await_count == before
        await hub.shutdown()
    finally:
        caplog.handler.removeFilter(log_filter)
        await checkpoints.aclose()
        await database.dispose()
