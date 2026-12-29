import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Interrupt
from sqlalchemy import event

from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.middleware.repository_access import resolve_resource
from ai_coding_harness.agent.turn_context import directory_for_sandbox
from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
from ai_coding_harness.config import Settings
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.sandbox.proxy import OpenSandboxProxy
from ai_coding_harness.server.turn import qa_read
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.test_work_tasks import _context, _database
from tests.turn_context import turn_context


@pytest.mark.parametrize("evict", [True, False])
async def test_inflight_resource_survives_cache_change(evict):
    turn = turn_context()
    key = (1, 2)
    sandbox = object()
    task = TaskContext(3, 2, "/original", task_id=1)
    session, workspace = object(), Workspace(sandbox, object(), task)
    turn.resources[key] = session, workspace
    barrier = asyncio.Barrier(2)

    async def reader():
        with turn.use_resource(key):
            await barrier.wait()
            await barrier.wait()
            assert turn.session is session and turn.workspace is workspace
            assert directory_for_sandbox(sandbox) == "/original"
            receipt = Workspace(sandbox, object(), task)
            turn.bind_workspace(session, receipt)
            assert turn.workspace is receipt
        assert directory_for_sandbox(sandbox) is None

    async def refresh():
        await barrier.wait()
        turn.resources.pop(key)
        if not evict:
            turn.resources[key] = object(), Workspace(sandbox, object(), TaskContext(3, 2, "/new", task_id=1))
        await barrier.wait()

    await asyncio.wait_for(asyncio.gather(reader(), refresh()), 5)
    if evict:
        assert key not in turn.resources
    else:
        assert turn.resources[key][1].task.repo_dir == "/new"


async def test_worktree_exclusion_across_workers():
    settings = Settings(_env_file=None, database_url=postgres_url())
    worker, other = PostgresTestDatabase(settings), PostgresTestDatabase(settings)
    path = "/tasks/11/22"
    attempted = asyncio.Event()

    @event.listens_for(other._execution_engine.sync_engine, "after_cursor_execute")
    def observe(conn, cursor, statement, *args):
        if "pg_try_advisory_lock" in statement:
            attempted.set()

    async def enter(directory, shared):
        async with other.workspace_execution(directory, shared=shared):
            return True

    try:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            async with worker.workspace_execution(path, shared=True):
                await enter(path, True)
                attempted.clear()
                writer = group.create_task(enter(path, False))
                await attempted.wait()
                assert not writer.done()
            assert await writer
            async with worker.workspace_execution(path, shared=False):
                await enter("/tasks/11/23", False)
                await enter("/tasks/12/22", False)
                for shared in (True, False):
                    attempted.clear()
                    pending = group.create_task(enter(path, shared))
                    await attempted.wait()
                    assert not pending.done()
    finally:
        await worker.dispose()
        await other.dispose()


async def test_qa_waits_for_coder_interrupt_and_resume_rechecks(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _), asyncio.timeout(12):
        settings = Settings(_env_file=None)
        coder, qa = _context(db), _context(db)
        key = db.binding_id
        rid = db.owner.get_repository(key).repository_id
        path = f"{settings.sandbox_project_dir}/tasks/11/{rid}"
        task = TaskContext(db.owner.db_id, key, path, task_id=11, branch="work")
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
        workspace = Workspace(sandbox, object(), task, {"base_commit": "a" * 40})
        coder.task_id = 11
        coder.opened_task = {"repositories": [{"session_repo_id": key, "worktree": path}]}
        coder.runtime.sandbox = sandbox
        coder.resources[11, key] = db.owner, workspace
        coder.binding_service.prepare = AsyncMock(return_value=(11, key))
        boundary = BoundaryMiddleware(policy_for("coder"), settings=settings, database=db)
        request = ToolCallRequest(
            tool_call={"name": "execute", "args": {"command": "pwd"}, "id": "cmd"},
            tool=None, state=None, runtime=SimpleNamespace(context=coder),
        )
        query = await resolve_resource(qa, settings, "qa", "ls", {"path": path})
        qa.runtime.sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout="HEAD x")))
        guard = qa_read.TaskGit.bound(db.owner, workspace)
        monkeypatch.setattr(qa_read, "_authorize", AsyncMock(return_value=guard))
        attempted = asyncio.Event()

        @event.listens_for(db._execution_engine.sync_engine, "after_cursor_execute")
        def observe(conn, cursor, statement, *args):
            if "pg_try_advisory_lock" in statement:
                attempted.set()

        async def pause(request):
            nonlocal reader
            attempted.clear()
            reader = asyncio.create_task(qa.binding_service.inspect_task(qa, query))
            await attempted.wait()
            qa.runtime.sandbox.run.assert_not_awaited()
            raise GraphInterrupt((
                Interrupt({"approval_id": "a"}), Interrupt({"approval_id": "b"}), Interrupt("unrelated"),
            ))

        reader = None
        with pytest.raises(GraphInterrupt):
            await boundary.awrap_tool_call(request, pause)
        assert "HEAD x" in await reader
        assert coder.approval_tasks == {"a": task, "b": task}
        sandbox.run.reset_mock()
        response = await boundary.awrap_tool_call(request, AsyncMock(side_effect=TimeoutError))
        assert response.status == "error" and "COMMAND_OUTCOME_UNKNOWN" in response.content
        sandbox.run.assert_awaited_once()
        success = ToolMessage(content="done", tool_call_id="cmd")
        assert await boundary.awrap_tool_call(request, AsyncMock(return_value=success)) == success

        # Eviction while waiting must fail closed before invoking the handler.
        handler = AsyncMock()
        async with db.workspace_execution(path, shared=True):
            attempted.clear()
            waiting = asyncio.create_task(boundary.awrap_tool_call(request, handler))
            await attempted.wait()
            del coder.resources[11, key]
        response = await waiting
        assert response.status == "error" and "WORKSPACE_UNAVAILABLE" in response.content
        handler.assert_not_awaited()


async def test_bound_command_disables_replay_on_timeout():
    turn = turn_context()
    sandbox = Mock(spec=OpenSandboxProxy)
    sandbox.run = AsyncMock(side_effect=TimeoutError)
    task = TaskContext(3, 2, "/tasks/1/2", task_id=1)
    turn.resources[1, 2] = turn.session, Workspace(sandbox, object(), task)
    with turn.use_resource((1, 2)), pytest.raises(TimeoutError):
        await OpenSandboxBackend(sandbox).aexecute("pytest")
    sandbox.run.assert_awaited_once_with("pytest", cwd=task.repo_dir, timeout=None, allow_replay=False)
