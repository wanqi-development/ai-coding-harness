"""Regressions for model-selected plan delivery and explicit PR continuation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langgraph.graph import START, MessagesState, StateGraph

from ai_coding_harness.agent.turn_context import current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
)
from ai_coding_harness.db.models import Plan, PlanCheckout, PlanRepository, PlanStep, User
from ai_coding_harness.server.turn.records import TurnRecords
from ai_coding_harness.session.manager import Session, SessionManager
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace, WorkspaceManager
from ai_coding_harness.tools.work_task import WorkTaskContext
from tests.postgres_database import PostgresTestDatabase, postgres_url


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial_status", "operation", "checkout_ok", "already_bound"), [
    ("failed", "execute", True, False),
    ("pending", "resume", True, False),
    ("pending", "execute", True, False),
    ("failed", "execute", False, False),
    ("failed", "execute", True, True),
    ("pending", "execute", True, True),
], ids=["retry-failed", "resume-already-reset", "first-claim", "preserve-failed-on-bind-failure",
        "retry-same-bound-task", "start-repaired-bound-plan"])
async def test_plan_open_allows_checkout_but_only_claim_starts_execution(initial_status, operation, checkout_ok, already_bound):
    import json

    from ai_coding_harness.server.turn.task_target import WorkTarget, bind_work_target
    from ai_coding_harness.tools.plan import build_plan_tools
    from tests.turn_context import tool_config, turn_context

    settings = Settings(_env_file=None, database_url=postgres_url())
    database = PostgresTestDatabase(settings)
    await database.prepare()
    try:
        sha = "a" * 40
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            row = await dao.create_session(db, public_id=uuid4(), user_id=1)
            await add_binding(
                db, session_id=row.id, platform="gitee", owner="team", name="backend",
                url="https://gitee.com/team/backend",
            )
            binding, = await list_bindings(db, row.id)
            session = Session(str(row.public_id), row.id, user_id=1, repositories={binding.id: binding})
            db.add(Plan(id=84, session_id=row.id, format_version=2, status=initial_status, content="acceptance"))
            await db.flush()
            db.add(PlanRepository(plan_id=84, session_repo_id=binding.id, position=1))
            db.add(PlanCheckout(plan_id=84, session_repo_id=binding.id, base_ref="main", base_commit=sha))
            bygone = {"attempts": [{"attempt": 1, "status": "failed"}]}
            complete = {"checks": [{"criterion": 1, "observation": "build passed"}]}
            db.add_all([
                PlanStep(plan_id=84, step_id="Build", position=1, goal="Build", status="done",
                         session_repo_id=binding.id, depends_on=[], write_scope=[], done_criteria=["build"],
                         evidence=complete),
                PlanStep(plan_id=84, step_id="Acceptance", position=2, goal="Acceptance", status=initial_status,
                         session_repo_id=binding.id, depends_on=["Build"], write_scope=[], done_criteria=["test"],
                         evidence=bygone if initial_status == "failed" else {"reset_history": [{"evidence": bygone}]}),
            ])
            original = await dao.create_work_task(
                db, session=session, session_repo_id=binding.id, plan_id=84, title="Acceptance",
                requirement_summary="existing", base_ref="main", branch="",
            )
            task_id = original.id
            original.repositories[0].branch = f"harness/task-{task_id}-repo-{binding.repository_id}"

        # PlanCheckout already pins the base. Only worktree validation calls the sandbox.
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0 if checkout_ok else 1)))
        runtime = SandboxRuntime(sandbox=sandbox, backend=object())
        manager = SimpleNamespace(workspaces=WorkspaceManager(
            settings=settings, database=database, store=None, safety=None,
        ))
        records = TurnRecords(database=database)
        target = WorkTarget(task_id=task_id, operation=operation)
        if already_bound:
            from ai_coding_harness.session.task_context import TaskContext

            runtime = Workspace(sandbox, runtime.backend, TaskContext(
                session.db_id, binding.id, f"/ai_coding/project/tasks/{task_id}/{binding.repository_id}", task_id=task_id,
                plan_id=84, operation="execute", branch=original.repositories[0].branch, base_ref="main",
            ))
            session = session.for_repository(binding.id)
            target = WorkTarget(task_id=task_id, operation=operation)
        if initial_status == "failed":
            with pytest.raises(ValueError, match="未处于执行状态"):
                await bind_work_target(
                    manager, database, records, session, runtime, target.model_copy(update={"operation": "resume"}),
                )
            async with database.session() as db:
                assert (await db.get(Plan, 84)).status == "failed"
                assert (await db.get(PlanStep, (84, "Acceptance"))).evidence == bygone
            sandbox.run.assert_not_awaited()
        with pytest.raises(ValueError, match="未处于执行状态"):
            await bind_work_target(manager, database, records, session, runtime, target)
        from ai_coding_harness.server.turn.work_task_service import open_task

        turn = turn_context(session=session)
        await open_task(manager, database, session, {"plan_id": 84}, turn)
        assert turn.plan.confirmed_plan_id == 84
        target = target.model_copy(update={"plan_id": 84})
        if checkout_ok:
            if operation == "execute" and not already_bound:
                from ai_coding_harness.agent.coder_target import TaskGrant
                from ai_coding_harness.server.turn.binding_service import WorkspaceBindingService

                sandbox.id, sandbox.generation = "sandbox", 1
                turn.base_workspace = session, runtime
                service = WorkspaceBindingService(manager=manager, database=database, records=records)
                grant = TaskGrant.capture(turn)
                await grant.verify(database, session)
                key = await service.step_repository(turn, 84, "Acceptance")
                resource = await service.prepare(turn, key)
                scoped, workspace = turn.resources[resource]
                assert grant == TaskGrant.capture(turn)
            else:
                scoped, workspace = await bind_work_target(manager, database, records, session, runtime, target)
            assert workspace.task.task_id == task_id and workspace.task.operation == operation
            assert workspace.task_payload()["plan_status"] == initial_status
            if already_bound:
                assert workspace.task.repo_dir == runtime.task.repo_dir
                sandbox.run.assert_awaited_once()
            # Preparing a checkout never claims a step.
            async with database.session() as db:
                plan = await db.get(Plan, 84)
                assert plan.status == initial_status and plan.started_at is None
                step = await db.get(PlanStep, (84, "Acceptance"))
                assert step.status == initial_status and step.execution_token is None
                if initial_status == "failed":
                    assert step.evidence == bygone
            graph_context = turn_context(task=workspace.task, session=scoped)
            graph_context.plan = turn.plan
            graph_context.opened_task = turn.opened_task
            graph_context.task_id = task_id
            coder = {tool.name: tool for tool in build_plan_tools(database, scoped, settings, reader="coder")}
            claim = json.loads(await coder["recordPlanStep"].ainvoke(
                {"plan_id": 84, "step_id": "Acceptance", "status": "running"}, config=tool_config(graph_context),
            ))
            assert claim["status"] == "running" and claim["execution_token"]
        else:
            with pytest.raises(ValueError, match="禁止自动重建"):
                await bind_work_target(manager, database, records, session, runtime, target)

        async with database.session() as db:
            plan = await db.get(Plan, 84)
            step = await db.get(PlanStep, (84, "Acceptance"))
            assert (plan.status, bool(plan.started_at)) == (("executing", True) if checkout_ok else (initial_status, False))
            assert (step.status, bool(step.execution_token)) == (("running", True) if checkout_ok else (initial_status, False))
            if checkout_ok or initial_status == "pending":
                assert step.evidence["reset_history"][0]["evidence"] == bygone
            done = await db.get(PlanStep, (84, "Build"))
            assert done.status == "done" and done.evidence == complete
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_direct_repository_target_scopes_runtime_without_mutating_session(tmp_path):
    import json
    from dataclasses import asdict

    from ai_coding_harness.server.turn.task_target import WorkTarget, bind_work_target
    from ai_coding_harness.session.task_context import TaskContext

    database = PostgresTestDatabase(Settings(
        _env_file=None, database_url=postgres_url(),
    ))
    await database.prepare()
    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            row = await dao.create_session(db, public_id=uuid4(), user_id=1)
            await add_binding(
                db, session_id=row.id, platform="gitee", owner="team", name="backend",
                url="https://gitee.com/team/backend",
            )
            await add_binding(
                db, session_id=row.id, platform="gitee", owner="team", name="frontend",
                url="https://gitee.com/team/frontend",
            )
            backend, frontend = await list_bindings(db, row.id)
        session = Session(
            public_id=str(row.public_id), db_id=row.id, user_id=row.user_id,
            repositories={backend.id: backend, frontend.id: frontend},
        )
        response = json.dumps({"branch": "main", "sha": "a" * 40, "revision": "b" * 32})
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=response)))
        runtime = SandboxRuntime(sandbox=sandbox, backend=object())
        manager = object.__new__(SessionManager)
        manager._db = database
        manager._settings = Settings(_env_file=None)
        manager.workspaces = WorkspaceManager(settings=manager._settings, database=database, store=None, safety=None)
        with pytest.raises(ValueError, match="只读"):
            await bind_work_target(manager, database, None, session, runtime, WorkTarget())
        with pytest.raises(ValueError, match="未绑定"):
            await manager.workspaces.prepare_repository(session, runtime, binding_id=frontend.id + 1)
        sandbox.run.assert_not_awaited()

        target = WorkTarget(session_repo_id=frontend.id)
        selected_session, selected_runtime = await bind_work_target(
            manager, database, None, session, runtime, target,
        )
        assert selected_runtime.task == TaskContext(
            session.db_id, frontend.id, selected_runtime.task.repo_dir, operation="verify",
        )
        assert TaskContext(**json.loads(json.dumps(asdict(selected_runtime.task)))) == selected_runtime.task
        assert selected_session.repo.repo == "frontend"
        assert selected_runtime.task.session_repo_id == frontend.id
        assert selected_runtime.task.repo_dir.endswith(f"/repos/repo-{frontend.repository_id}")
        assert selected_runtime.sandbox is runtime.sandbox
        assert selected_runtime.backend is not runtime.backend
        assert frontend.url in sandbox.run.await_args.args[0]
        assert session.repo is None
        assert not hasattr(runtime, "task")
        _, other = await manager.workspaces.prepare_repository(session, runtime, binding_id=backend.id)
        assert other.sandbox is selected_runtime.sandbox
        assert other.backend is not selected_runtime.backend
        sandbox.run.reset_mock()
        sandbox.run.return_value = SimpleNamespace(exit_code=0, stdout="", stderr="")
        for workspace in (selected_runtime, other, selected_runtime):
            await workspace.backend.default.aexecute("pwd")
        assert [call.kwargs["cwd"] for call in sandbox.run.await_args_list] == [
            selected_runtime.task.repo_dir, f"{manager._settings.sandbox_project_dir}/{backend.checkout_subdir}",
            selected_runtime.task.repo_dir,
        ]
        async with database.session() as db:
            assert not await dao.list_repository_tasks(db, session=session, session_repo_id=frontend.id)
    finally:
        await database.dispose()


async def test_task_updates_use_native_workspace_and_checkpoint_latest_binding():
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.tools.work_task import _set_task
    from tests.turn_context import turn_context

    session = SimpleNamespace(db_id=1)
    original = TaskContext(1, 8, "/plans/79/repo-8", task_id=12, plan_id=79, operation="verify")
    context = turn_context(task=original, session=session)
    tools = WorkTaskContext(None, session, workspace=context.workspace)
    backend = context.runtime.backend

    def update(state):
        assert current_turn() is context
        _set_task(tools, {
            "task_id": 12, "session_repo_id": 8, "plan_id": 79, "pull_request_id": 39,
            "branch": "feature/test", "base_ref": "main", "current_summary": "updated",
        })
        assert tools.task is context.task
        other = turn_context(task=TaskContext(1, 9, "/other", task_id=15), session=session)
        stale = WorkTaskContext(None, session, workspace=other.workspace)
        assert not stale.matches(12) and not stale.matches(15)
        assert context.task.delivery_only
        assert context.task.checkpoint()["pull_request_id"] == 39
        assert context.workspace.task_payload()["current_summary"] == "updated"
        assert context.workspace.backend is backend
        assert original.pull_request_id is None
        return {"messages": []}

    graph = StateGraph(MessagesState).add_node("update", update).add_edge(START, "update").compile()
    await graph.ainvoke({"messages": []}, context=context)


def test_workspace_payload_cannot_override_verified_identity():
    from ai_coding_harness.session.task_context import TaskContext
    from tests.turn_context import turn_context

    bound = TaskContext(1, 8, "/repo", task_id=12, plan_id=79)
    context = turn_context(task=bound, details={"task_id": 9, "plan_id": 7, "session_repo_id": 4})
    payload = context.workspace.task_payload()
    assert (payload["task_id"], payload["plan_id"], payload["session_repo_id"]) == (12, 79, 8)
    assert turn_context(task=TaskContext(1, 8, "/repo"), details=payload).workspace.task_payload() is None
