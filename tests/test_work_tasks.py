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
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ai_coding_harness.config import Settings
from ai_coding_harness.db import Base, dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import User
from ai_coding_harness.session.context import Session
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.postgres_database import postgres_url
from tests.turn_context import tool_config, turn_context


@asynccontextmanager
async def _database(tmp_path: Path):
    engine = create_async_engine(postgres_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    class _Db:
        @asynccontextmanager
        async def session(self):
            async with factory() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

    db = _Db()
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
        await engine.dispose()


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
            with pytest.raises(ValueError, match="方案尚未结束"):
                await dao.update_work_task(sql, session=db.owner, task_id=expected.id, status="closed")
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


async def test_query_does_not_create_and_document_is_independent(tmp_path):
    async with _database(tmp_path) as (db, _):
        first = _context(db)
        assert await _invoke(db, first, "getWorkTask", task_id=999) == []
        assert first.target_scope.task_id is None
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
        assert read.target_scope.task_id is None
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
            assert "原任务" in opened["reason"]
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
        doc = {"document": {"session_repo_ids": keys, "requirement": "更新 API 文档"}}
        task_id = (await _invoke(db, turn, "openWorkTask", target=doc))["task_id"]
        updated = await _invoke(db, turn, "updateWorkTask", task_id=task_id, title="API 文档")
        assert updated["title"] == "API 文档" and len(updated["repositories"]) == 2
        assert turn.task is None
        missing = await _invoke(db, turn, "startTaskWork", task_id=task_id)
        assert "session_repo_id" in missing["reason"]
        sandbox.run.assert_not_called()
        for n, key in enumerate(keys):
            payload = await _invoke(db, turn, "startTaskWork", task_id=task_id, session_repo_id=key)
            assert payload["worktree"].endswith(f"/tasks/{task_id}/{db.owner.repositories[key].repository_id}")
            assert turn.task.session_repo_id == key
            rows = await _invoke(db, turn, "getWorkTask", task_id=task_id)
            assert sum(row["prepared"] for row in rows[0]["repositories"]) == n + 1
            receipt = await _invoke(db, turn, "recordTaskSubmission", task_id=task_id, commit_sha=sha,
                                    branch=payload["branch"], base_ref="main", summary="README", merged_summary="docs")
            assert receipt["latest_commit_sha"] == sha and not receipt["latest_head_sha"]
        git = await _invoke(db, turn, "startTaskGit", task_id=task_id, session_repo_id=keys[-1])
        assert git["task_id"] == turn.task.task_id and turn.task.operation == "deliver"
        snapshot = turn.task.checkpoint()
        _, restored = await turn.binding_service.restore(*turn.base_workspace, snapshot)
        assert restored.task.checkpoint() == snapshot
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


async def test_invalid_repository_and_unprepared_git_do_not_grant_access(tmp_path):
    async with _database(tmp_path) as (db, _):
        turn = _context(db)
        doc = {"document": {"session_repo_ids": [db.binding_id], "requirement": "更新文档"}}
        task_id = (await _invoke(db, turn, "openWorkTask", target=doc))["task_id"]
        for args in ({"session_repo_id": db.binding_id + 99}, {}):
            rejected = await _invoke(db, turn, "startTaskGit", task_id=task_id, **args)
            assert not rejected["ok"] and turn.task is None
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
