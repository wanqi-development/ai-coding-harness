"""Durable code-task conflict handling and cumulative coder submissions."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import User
from ai_coding_harness.session.context import Session
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.turn_context import tool_config, turn_context


@asynccontextmanager
async def _database(tmp_path: Path):
    db = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    await db.prepare()
    async with db.session() as session:
        row = User(username="owner")
        session.add(row)
        await session.flush()
        user_id = row.id
        owner = await dao.create_session(session, public_id=uuid4(), user_id=user_id)
        await add_binding(
            session, session_id=owner.id, platform="gitee", owner="OWNER", name="REPO", url="https://gitee.com/OWNER/REPO",
        )
        db.owner = Session.from_row(owner)
        db.owner.repositories = repository_index(await list_bindings(session, owner.id))
        (db.binding_id,) = db.owner.repositories
        db.owner = db.owner.for_repository(db.binding_id)
    try:
        yield db, user_id
    finally:
        await db.dispose()


def _tool(db, user_id: int, name: str):
    ctx = WorkTaskContext(
        database=db,
        session=db.owner, repo_dir="/repo",
    )
    return next(item for item in build_work_task_tools(ctx) if item.name == name)


@pytest.mark.asyncio
async def test_plan_task_scope_separates_same_repo_and_direct_tasks(tmp_path):
    from ai_coding_harness.db.models import Plan, PlanRepository

    async with _database(tmp_path) as (db, _), db.session() as sql:
        plans = [Plan(session_id=db.owner.db_id, content="separate") for _ in range(2)]
        sql.add_all(plans)
        await sql.flush()
        sql.add_all([PlanRepository(plan_id=plan.id, session_repo_id=db.binding_id, position=1)
                     for plan in plans])
        await sql.flush()
        tasks = [await dao.create_work_task(
            sql, session=db.owner, session_repo_id=db.binding_id, plan_id=pid,
            title="task", requirement_summary="req",
        ) for pid in (plans[0].id, plans[1].id, None)]
        for plan, expected in zip(plans, tasks[:2], strict=True):
            task = await dao.get_task_by_plan(
                sql, session=db.owner, plan_id=plan.id,
            )
            assert task is expected
            assert await dao.get_task_by_id(sql, session=db.owner, task_id=expected.id) is expected
        assert await dao.list_repository_tasks(
            sql, session=db.owner, session_repo_id=db.binding_id,
        ) == [tasks[-1]]


def _context(db, manager=None):
    from ai_coding_harness.server.turn.binding_service import WorkspaceBindingService
    from ai_coding_harness.server.turn.records import TurnRecords

    turn = turn_context(session=db.owner)
    turn.binding_service = WorkspaceBindingService(manager=manager, database=db, records=TurnRecords(database=db))
    return turn


async def _invoke(db, turn, name, **kwargs):
    return json.loads(await _tool(db, db.owner.user_id, name).ainvoke(kwargs, config=tool_config(turn)))


async def test_base_reads_reuse_one_turn_and_discard_concurrent_change(tmp_path):
    from langchain_core.messages import ToolMessage
    from langgraph.prebuilt.tool_node import ToolCallRequest

    from ai_coding_harness.agent.middleware import BoundaryMiddleware
    from ai_coding_harness.safety.policy import policy_for
    from ai_coding_harness.session.workspace import WorkspaceManager

    async with _database(tmp_path) as (db, _):
        settings = Settings(_env_file=None, gitee_base_branch="develop")
        manager = SimpleNamespace(workspaces=WorkspaceManager(settings=settings, database=db, store=None, safety=None))
        service = BoundaryMiddleware(policy_for("qa"), settings=settings)
        calls = []
        changed = False

        async def run(command, **kwargs):
            prepare = "set -eu" in command
            calls.append("prepare" if prepare else "verify")
            data = {"branch": settings.gitee_base_branch, "sha": "a" * 40, "revision": "b" * 32}
            return SimpleNamespace(exit_code=int(changed), stdout=json.dumps(data if prepare else {}))

        async def read(turn, *, race=False):
            if turn.runtime.sandbox is None:
                turn.runtime.sandbox = SimpleNamespace(run=run)
            request = ToolCallRequest(
                tool_call={"name": "read_file", "args": {"file_path": "README.md"}, "id": "read"},
                tool=None, state=None, runtime=SimpleNamespace(context=turn),
            )

            async def handler(request):
                nonlocal changed
                assert turn.workspace.base_version.branch == settings.gitee_base_branch
                changed = race
                return ToolMessage(content="file-content", tool_call_id="read")

            return await service.awrap_tool_call(request, handler)

        turn = _context(db, manager)
        for _ in range(2):
            assert (await read(turn)).content == "file-content"
        assert calls == ["prepare", "verify", "verify", "verify"]
        settings.gitee_base_branch = "main"
        await read(turn)
        assert calls[-2:] == ["prepare", "verify"]
        result = await read(_context(db, manager), race=True)
        assert calls[-2:] == ["prepare", "verify"]
        assert "WORKSPACE_UNAVAILABLE" in result.content and "file-content" not in result.content

        turn = _context(db, manager)
        dirty = json.dumps({"branch": "main", "sha": "a" * 40, "changes": {"new": "??"}, "fingerprint": "f"})
        turn.runtime.sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=dirty)))

        async def notify(message):
            settings.gitee_base_branch = "other"
            return True

        turn.events.workspace_notice = notify
        with pytest.raises(ValueError, match="配置已变化"):
            await turn.binding_service.prepare(turn, db.binding_id, base=True)
        turn.runtime.sandbox.run.assert_awaited_once()


async def test_query_does_not_create_and_document_is_independent(tmp_path):
    async with _database(tmp_path) as (db, _):
        first = _context(db)
        assert await _invoke(db, first, "getWorkTask", task_id=999) == []
        assert first.task_id is None
        doc = {"document": {"session_repo_ids": [db.binding_id], "requirement": "更新 README"}}
        one = await _invoke(db, first, "openWorkTask", target=doc)
        assert "source" not in one and one["plan_id"] is None and not one["repositories"][0]["prepared"]
        assert first.task is None
        assert (await _invoke(db, first, "openWorkTask", target=doc))["code"] == "TARGET_MISMATCH"
        other = _context(db)
        two = await _invoke(db, other, "openWorkTask", target=doc)
        assert one["task_id"] != two["task_id"]
        read = _context(db)
        rows = await _invoke(db, read, "getWorkTask")
        assert {row["task_id"] for row in rows} == {one["task_id"], two["task_id"]}
        assert read.task_id is None
        resumed = await _invoke(db, read, "openWorkTask", target={"task_id": one["task_id"]})
        assert resumed == one
        assert (await _invoke(db, read, "openWorkTask", target={"task_id": two["task_id"]}))["code"] == "TARGET_MISMATCH"


@pytest.mark.parametrize("source", ["agent", "external", "unknown"])
async def test_pr_ownership_and_reuse(tmp_path, source):
    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            pull = await dao.upsert_pull_request(sql, platform="gitee", owner="owner", repo="repo",
                                                 number=17, state="open", source=source,
                                                 head_ref="feature/x", head_sha="a" * 40, base_ref="main")
        tracker = SimpleNamespace(lookup=AsyncMock(return_value=({}, pull)))
        manager = SimpleNamespace(workspaces=SimpleNamespace(pull_tracker=lambda _: tracker))
        target = {"session_repo_id": db.binding_id, "pr_number": 17}
        turn = _context(db, manager)
        assert await _invoke(db, turn, "getWorkTask", **target) == []
        tracker.lookup.assert_not_called()
        opened = await _invoke(db, turn, "openWorkTask", target=target)
        if source == "agent":
            assert "原任务" in opened["message"]
            async with db.session() as sql:
                original = await dao.create_work_task(sql, session=db.owner, session_repo_id=db.binding_id,
                                                      requirement_summary="original", title="original")
                await dao.link_work_task_pull(sql, session=db.owner, session_repo_id=db.binding_id,
                                              task_id=original.id, pull_request_id=pull.id)
            opened = await _invoke(db, turn, "openWorkTask", target=target)
            assert opened["task_id"] == original.id
        else:
            assert "source" not in opened and opened["repositories"][0]["pr_state"] == "open"
        later = await _invoke(db, _context(db, manager), "openWorkTask", target=target)
        assert later["task_id"] == opened["task_id"]
        assert len(await _invoke(db, turn, "getWorkTask", **target)) == 1


async def test_multi_document_prepares_only_requested_repository_and_restores(tmp_path):
    from ai_coding_harness.server.turn.continuation import TurnContinuation
    from ai_coding_harness.session.workspace import WorkspaceManager

    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            await add_binding(sql, session_id=db.owner.db_id, platform="gitee", owner="owner",
                              name="api", url="https://gitee.com/owner/api")
            db.owner.set_repositories(await list_bindings(sql, db.owner.db_id))
        settings = Settings(_env_file=None)
        manager = SimpleNamespace(workspaces=WorkspaceManager(settings=settings, database=db, store=None, safety=None))
        turn = _context(db, manager)
        sha = "a" * 40
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=f"main\n{sha}")))
        turn.runtime.sandbox = sandbox
        keys = list(db.owner.repositories)
        assert not await manager.workspaces._requires_original_repository(keys[0])
        doc = {"document": {"session_repo_ids": keys, "requirement": "更新 API 文档"}}
        task_id = (await _invoke(db, turn, "openWorkTask", target=doc))["task_id"]
        updated = await _invoke(db, turn, "updateWorkTask", task_id=task_id, title="API 文档")
        assert updated["title"] == "API 文档" and len(updated["repositories"]) == 2
        assert turn.task is None
        from ai_coding_harness.agent.middleware.repository_access import resolve_resource
        from ai_coding_harness.core.tool_errors import BindingError

        with pytest.raises(BindingError) as ambiguous:
            await resolve_resource(turn, settings, "coder", "execute", {"command": "pwd"})
        assert ambiguous.value.details["session_repo_ids"] == sorted(keys)
        sandbox.run.assert_not_called()
        for n, key in enumerate(keys):
            path = next(r["worktree"] for r in turn.opened_task["repositories"] if r["session_repo_id"] == key)
            assert path.endswith(f"/tasks/{task_id}/{db.owner.repositories[key].repository_id}")
            resource = await resolve_resource(turn, settings, "coder", "read_file", {"file_path": path + "/README"})
            with turn.use_resource(resource):
                assert turn.task.session_repo_id == key
                snapshot = turn.task.checkpoint()
            assert turn.task is None
            rows = await _invoke(db, turn, "getWorkTask", task_id=task_id)
            assert sum(row["prepared"] for row in rows[0]["repositories"]) == n + 1
            assert await manager.workspaces._requires_original_repository(key)
        before = sandbox.run.await_count
        assert await turn.binding_service.prepare(turn, keys[-1], existing=True) == (task_id, keys[-1])
        assert sandbox.run.await_count == before + 1
        assert "git clone" not in sandbox.run.await_args.args[0]
        sandbox.run.return_value.exit_code = 1
        with pytest.raises(BindingError, match="工作区"):
            await turn.binding_service.prepare(turn, keys[-1])
        assert (task_id, keys[-1]) not in turn.resources
        sandbox.run.return_value.exit_code = 0
        await turn.binding_service.prepare(turn, keys[-1])
        turn.approval_tasks["git"] = turn.resources[(task_id, keys[-1])][1].task
        collector = SimpleNamespace(
            snapshot=lambda: SimpleNamespace(text="", parts=[], run_events=[]),
            run_log=SimpleNamespace(usage_snapshot=dict),
        )
        saved = TurnContinuation.capture(turn, collector, (), approval_id="git")
        assert not TurnContinuation.capture(turn, collector, (), approval_id="unbound").workspace_checkpoint()
        checkpoint = json.loads(json.dumps(saved.workspace_checkpoint()))
        assert checkpoint["repository_id"] == db.owner.get_repository(keys[-1]).repository_id
        _, restored = await turn.binding_service.restore(*turn.base_workspace, checkpoint)
        assert restored.task.checkpoint() == snapshot
        before = sandbox.run.await_count
        with pytest.raises(ValueError):
            await turn.binding_service.restore(
                *turn.base_workspace, {**checkpoint, "repository_id": db.owner.get_repository(keys[0]).repository_id},
            )
        assert sandbox.run.await_count == before
        with pytest.raises(ValueError):
            await turn.binding_service.restore(*turn.base_workspace, {**snapshot, "session_repo_id": keys[0]})


async def test_plan_only_opens_and_does_not_start(tmp_path):
    from ai_coding_harness.db.models import Plan, PlanRepository

    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            sql.add(Plan(id=57, session_id=db.owner.db_id, content="plan", title="new", status="failed"))
            await sql.flush()
            sql.add(PlanRepository(plan_id=57, session_repo_id=db.binding_id, position=1))
        turn = _context(db)
        opened = await _invoke(db, turn, "openWorkTask", target={"plan_id": 57})
        assert opened["plan_id"] == 57 and turn.plan.confirmed_plan_id is None
        assert await _invoke(db, _context(db), "openWorkTask", target={"plan_id": 57}) == opened
        async with db.session() as sql:
            assert (await sql.get(Plan, 57)).status == "failed"


async def _revised_scope(db):
    from ai_coding_harness.tools.plan import build_plan_tools

    async with db.session() as sql:
        for name in ("api", "ui"):
            await add_binding(sql, session_id=db.owner.db_id, platform="gitee", owner="owner",
                              name=name, url=f"https://gitee.com/owner/{name}")
        db.owner.set_repositories(await list_bindings(sql, db.owner.db_id))
    a, b, c = db.owner.repositories
    tools = build_plan_tools(db, db.owner, Settings(_env_file=None))
    create = next(tool for tool in tools if tool.name == "create_plan")
    plan = json.loads(await create.ainvoke({
        "title": "scope", "content": "change",
        "steps": [{"step_id": "A", "session_repo_id": a, "goal": "first"},
                  {"step_id": "B", "session_repo_id": b, "goal": "second", "depends_on": ["A"]}],
    }))
    target = {"plan_id": plan["plan_id"]}
    async with db.session() as sql:
        await dao.set_plan_status(sql, plan["plan_id"], "failed", session_id=db.owner.db_id)
    turn = _context(db)
    opened = await turn.binding_service.bind_tool(turn, {"target": target}, call_id="open", terms=())
    task_id = json.loads(opened)["task_id"]
    revised = json.loads(await create.ainvoke({**target, "steps": [{"step_id": "B", "session_repo_id": c}]}))
    assert revised["plan_id"] == plan["plan_id"]
    assert await turn.binding_service.bind_tool(turn, {"target": target}, call_id="open", terms=()) == opened
    return target, task_id, a, b, c


async def test_plan_reopen_syncs_only_changed_bindings(tmp_path):
    from ai_coding_harness.db.models import WorkTaskRepository

    async with _database(tmp_path) as (db, _):
        target, task_id, a, b, c = await _revised_scope(db)
        async with db.session() as sql:
            kept = await sql.get(WorkTaskRepository, (task_id, a))
            kept.branch, kept.base_ref, kept.base_commit, kept.prepared = "feature", "main", "a" * 40, True
        direct = await _invoke(db, _context(db), "openWorkTask", target={"task_id": task_id})
        assert {r["session_repo_id"] for r in direct["repositories"]} == {a, b}
        turn = _context(db)
        synced = await _invoke(db, turn, "openWorkTask", target=target)
        assert synced == turn.opened_task and synced["task_id"] == task_id
        repos = {r["session_repo_id"]: r for r in synced["repositories"]}
        assert set(repos) == {a, c} and not repos[c]["prepared"]
        assert repos[a]["prepared"] and repos[a]["branch"] == "feature"
        assert await _invoke(db, _context(db), "openWorkTask", target=target) == synced


async def test_plan_reopen_waits_for_concurrent_revision(tmp_path, monkeypatch):
    from ai_coding_harness.db.models import PlanRepository

    async with _database(tmp_path) as (db, _):
        target, task_id, a, _b, c = await _revised_scope(db)
        locking = asyncio.Event()
        get_plan = dao.get_plan

        async def observe_lock(*args, **kwargs):
            if kwargs.get("for_update"):
                locking.set()
            return await get_plan(*args, **kwargs)

        async with db.session() as sql:
            plan = await get_plan(sql, session_id=db.owner.db_id, for_update=True, **target)
            await sql.delete(await sql.get(PlanRepository, (plan.id, a)))
            await sql.flush()
            monkeypatch.setattr(dao, "get_plan", observe_lock)
            opening = asyncio.create_task(_invoke(db, _context(db), "openWorkTask", target=target))
            await asyncio.wait_for(locking.wait(), 5)
        result = await asyncio.wait_for(opening, 5)
        assert result["task_id"] == task_id
        assert [row["session_repo_id"] for row in result["repositories"]] == [c]


@pytest.mark.parametrize("history", ["baseline", "submission", "checkout", "pr", "rollback"])
async def test_scope_change_preserves_evidence_and_rolls_back(tmp_path, monkeypatch, history):
    from ai_coding_harness.db.models import PlanCheckout, TaskSubmission, WorkTaskRepository
    from ai_coding_harness.server.turn import work_task_service

    async with _database(tmp_path) as (db, _):
        target, task_id, a, b, c = await _revised_scope(db)
        async with db.session() as sql:
            if history == "baseline":
                (await sql.get(WorkTaskRepository, (task_id, b))).base_commit = "b" * 40
            elif history == "submission":
                sql.add(TaskSubmission(task_id=task_id, session_repo_id=b, branch="topic",
                                       commit_sha="b" * 40, head_sha="b" * 40, summary="saved"))
            elif history == "pr":
                repo = db.owner.get_repository(b)
                await dao.upsert_pull_request(sql, platform=repo.platform, owner=repo.owner, repo=repo.name,
                                              number=11, state="closed", **target)
            elif history == "checkout":
                sql.add(PlanCheckout(**target, session_repo_id=b, base_ref="main", base_commit="b" * 40))
            else:
                def fail(manager, session, task, status):
                    assert {row.session_repo_id for row in task.repositories} == {a, c}
                    raise ValueError("descriptor failed")

                monkeypatch.setattr(work_task_service, "task_descriptor", fail)
        turn = _context(db)
        result = await _invoke(db, turn, "openWorkTask", target=target)
        assert result["code"] == ("BINDING_FAILED" if history == "rollback" else "TASK_SCOPE_CONFLICT")
        if history == "rollback":
            assert "descriptor failed" in str(result)
        assert not turn.task_id and not turn.opened_task
        async with db.session() as sql:
            task = await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)
            assert {row.session_repo_id for row in task.repositories} == {a, b}
            if history == "submission":
                assert len(await dao.submissions_for(sql, task_id, b)) == 1


async def test_invalid_repository_and_unprepared_git_do_not_grant_access(tmp_path):
    async with _database(tmp_path) as (db, _):
        turn = _context(db)
        doc = {"document": {"session_repo_ids": [db.binding_id], "requirement": "更新文档"}}
        task_id = (await _invoke(db, turn, "openWorkTask", target=doc))["task_id"]
        for key in (db.binding_id + 99, db.binding_id):
            with pytest.raises(ValueError):
                await turn.binding_service.prepare(turn, key, existing=True)
            assert turn.task is None and turn.task_id == task_id
        with pytest.raises(ValueError):
            async with db.session() as sql:
                await dao.create_work_task(
                    sql, session=db.owner, session_repo_id=db.binding_id,
                    repository_ids=[db.binding_id, db.binding_id + 99], title="other", requirement_summary="other",
                )
        assert len(await _invoke(db, turn, "getWorkTask")) == 1


async def test_document_replay_only_creates_one_task(tmp_path):
    async with _database(tmp_path) as (db, _):
        turn = _context(db)
        run = turn.binding_service.bind_tool
        values = {"target": {"document": {"session_repo_ids": [db.binding_id], "requirement": "update docs"}}}
        result = await run(turn, values, call_id="open", terms=())
        assert json.loads(result)["task_id"] > 0
        assert await run(turn, values, call_id="open", terms=()) == result
        assert len(await _invoke(db, turn, "getWorkTask")) == 1


@pytest.mark.parametrize("kind", ["plan", "pr", "document"])
async def test_concurrent_open_and_worker_replay(tmp_path, kind):
    from datetime import UTC, datetime

    from sqlalchemy import func, select

    from ai_coding_harness.db.models import ExecutionRun, Plan, PlanRepository, WorkTask
    from ai_coding_harness.server.output_run_context import current_execution_id

    async with _database(tmp_path) as (db, _):
        manager = None
        async with db.session() as sql:
            if kind == "plan":
                sql.add(Plan(id=70, session_id=db.owner.db_id, status="pending", content="test"))
                await sql.flush()
                sql.add(PlanRepository(plan_id=70, session_repo_id=db.binding_id, position=1))
                target = {"plan_id": 70}
            elif kind == "pr":
                pull = await dao.upsert_pull_request(
                    sql, platform="gitee", owner="owner", repo="repo", number=27, state="open",
                    source="external", head_ref="feature/test", base_ref="main", head_sha="a" * 40,
                )
                tracker = SimpleNamespace(lookup=AsyncMock(return_value=({}, pull)))
                manager = SimpleNamespace(workspaces=SimpleNamespace(pull_tracker=lambda _: tracker))
                target = {"session_repo_id": db.binding_id, "pr_number": 27}
            else:
                sql.add(ExecutionRun(id="request", session_id=db.owner.db_id, thread_id="thread", run_id="run",
                                     execution_type="chat", status="running", created_at=datetime.now(UTC)))
                target = {"document": {"session_repo_ids": [db.binding_id], "requirement": "docs"}}

        async def open_once():
            turn = _context(db, manager)
            return await _invoke(db, turn, "openWorkTask", target=target)

        token = current_execution_id.set("request" if kind == "document" else None)
        try:
            first, second = await asyncio.gather(open_once(), open_once())
            assert first["task_id"] == second["task_id"]
            assert not first["repositories"][0]["prepared"]
            if kind == "document":
                target["document"]["requirement"] = "changed"
                assert (await open_once())["code"] == "TARGET_MISMATCH"
                target["document"]["requirement"] = "docs"
            async with db.session() as sql:
                row = await sql.get(WorkTask, first["task_id"])
                row.status = "closed"
                row.finished_at = datetime.now(UTC)
            assert not (await open_once())["ok"]
            async with db.session() as sql:
                assert await sql.scalar(select(func.count()).select_from(WorkTask)) == 1
        finally:
            current_execution_id.reset(token)


async def test_parallel_access_is_scoped_and_failure_is_local(tmp_path):
    from ai_coding_harness.agent.middleware.repository_access import resolve_resource
    from ai_coding_harness.core.tool_errors import BindingError
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.session.workspace import Workspace

    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            await add_binding(sql, session_id=db.owner.db_id, platform="gitee", owner="owner",
                              name="frontend", url="https://gitee.com/owner/frontend")
            db.owner.set_repositories(await list_bindings(sql, db.owner.db_id))
        settings = Settings(_env_file=None)
        turn = _context(db)
        a, b = db.owner.repositories
        result = await _invoke(db, turn, "openWorkTask", target={
            "document": {"session_repo_ids": [a, b], "requirement": "接口和页面"},
        })
        task_id = result["task_id"]
        counts = {}
        barrier = asyncio.Event()

        async def prepare(manager, database, records, session, runtime, target, *, notify=None):
            key = target.session_repo_id
            binding = session.get_repository(key)
            pair = target.task_id, key
            counts[pair] = counts.get(pair, 0) + 1
            if key == b and counts[pair] == 1:
                raise ValueError("offline")
            if target.task_id:
                path = f"{result['task_root']}/{binding.repository_id}"
                async with db.session() as sql:
                    row = await dao.get_task_repository(sql, session=session, task_id=task_id,
                                                        session_repo_id=key, lock=True)
                    row.prepared, row.branch, row.base_ref, row.base_commit = True, "test", "main", "a" * 40
            else:
                path = f"{settings.sandbox_project_dir}/{binding.checkout_subdir}"
            task = TaskContext(session.db_id, key, path, task_id=target.task_id,
                               operation=target.operation, branch="test", base_ref="main")
            return session.for_repository(key), Workspace(runtime.sandbox, pair, task, {"base_commit": "a" * 40})

        turn.runtime.sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
        turn.binding_service._bind_fn = prepare

        async def access(key):
            pair = await resolve_resource(turn, settings, "coder", "execute", {"command": "pwd", "session_repo_id": key})
            with turn.use_resource(pair):
                if key == a:
                    await asyncio.wait_for(barrier.wait(), timeout=5)
                else:
                    barrier.set()
                    await asyncio.sleep(0)
                assert turn.runtime.backend == (task_id, key)
                assert turn.task.session_repo_id == turn.session.target_binding.id == key

        with pytest.raises(ValueError, match="offline"):
            await access(b)
        await asyncio.gather(access(a), access(b), access(a))
        assert counts == {(task_id, a): 1, (task_id, b): 2}
        assert turn.task is None and turn.session is db.owner
        path = f"{settings.sandbox_project_dir}/{db.owner.repositories[a].checkout_subdir}/README"
        base = await resolve_resource(turn, settings, "orchestrate", "read_file", {"file_path": path})
        assert base == (None, a) and (task_id, a) in turn.resources
        with pytest.raises(BindingError):
            await resolve_resource(turn, settings, "coder", "write_file", {"file_path": path})
        with pytest.raises(BindingError):
            await resolve_resource(turn, settings, "coder", "execute",
                                   {"session_repo_id": b, "command": f"git -C {path} push"})
        other = await _invoke(db, turn, "openWorkTask", target={"task_id": task_id + 1})
        assert other["code"] == "TARGET_MISMATCH"
        await access(a)
        assert counts[(task_id, a)] == 1
