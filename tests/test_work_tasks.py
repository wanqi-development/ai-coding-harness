"""Durable code-task conflict handling and cumulative coder submissions."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.runnables.config import var_child_runnable_config
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.db import Base, dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import PullRequest, User
from ai_coding_harness.server.pull_tracking import PullTracker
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
@pytest.mark.parametrize("relation", ["new", "unclear"])
async def test_creating_task_does_not_query_unrelated_open_pull_requests(tmp_path, relation):
    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            await dao.upsert_pull_request(
                sql, platform="gitee", owner="owner", repo="repo", number=7, state="open",
                source=dao.PR_SOURCE_AGENT,
            )
        client = SimpleNamespace(get_pull=AsyncMock())
        tracker = PullTracker(
            Settings(_env_file=None), db,
            RepoSpec(platform=Platform.GITEE, owner="owner", repo="repo", token=""),
            1, client,
        )
        open_task = next(t for t in build_work_task_tools(
            WorkTaskContext(db, db.owner, pulls=tracker, repo_dir="/repo"),
        ) if t.name == "openWorkTask")
        assert '"task_id"' in await open_task.ainvoke({
            "requirement_summary": "更新启动文档", "relation": relation,
            "change_kind": "documentation", "operation": "execute",
        })
        client.get_pull.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["merged", "closed"])
async def test_target_pr_rework_and_new_work_after_remote_completion(tmp_path, terminal):
    async with _database(tmp_path) as (db, _):
        session_id = db.owner.db_id
        raw = {
            "number": 34, "title": "原需求", "state": "open",
            "head": {"ref": "feature/topic", "sha": "a" * 40},
            "base": {"ref": "main"},
        }
        client = SimpleNamespace(get_pull=AsyncMock(return_value=raw))
        runtime = SimpleNamespace(sandbox=SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(
            exit_code=1, stdout="__HARNESS_WORKTREE_DIRTY__", stderr="",
        ))))
        tracker = PullTracker(
            Settings(_env_file=None), db,
            RepoSpec(platform=Platform.GITEE, owner="owner", repo="repo", token=""),
            session_id, client, runtime=runtime, repo_url="https://gitee.com/owner/repo.git", repo_dir="/repo",
        )
        open_task = next(t for t in build_work_task_tools(
            WorkTaskContext(db, db.owner, pulls=tracker, repo_dir="/repo"),
        ) if t.name == "openWorkTask")
        context = turn_context(session=db.owner)
        token = var_child_runnable_config.set(tool_config(context))
        try:
            args = {"requirement_summary": "继续补测试", "relation": "same", "pr_number": 34}
            assert "未提交" in await open_task.ainvoke(args)
            assert context.task is None
            local_head = "b" * 40
            runtime.sandbox.run.return_value = SimpleNamespace(
                exit_code=0, stdout=f"__HARNESS_SYNCED__ {local_head}\n", stderr="",
            )
            payload = json.loads(await open_task.ainvoke({**args, "pr_number": None}))
            assert payload["pr_number"] == 34
            assert payload["pr_head_sha"] == raw["head"]["sha"]
            assert payload["local_head_sha"] == local_head
            assert context.workspace.task_payload() == payload
            task_id = context.task.task_id
            assert task_id is not None
            assert context.pr.refs == {"base": "main", "head": "feature/topic"}
            runtime.sandbox.run.reset_mock()
            client.get_pull.reset_mock()
            args_new = {"requirement_summary": "更新无关的部署文档", "relation": "new",
                        "change_kind": "documentation", "operation": "execute"}
            assert "TARGET_MISMATCH" in await open_task.ainvoke(args_new)
            # An unrelated requirement starts a fresh logical turn.
            context = turn_context(session=db.owner)
            var_child_runnable_config.set(tool_config(context))
            assert "当前工作区不能开始新的写代码任务" in await open_task.ainvoke(args_new)
            client.get_pull.assert_awaited_once_with(owner="owner", repo="repo", number=34)
            runtime.sandbox.run.assert_not_awaited()
            client.get_pull.reset_mock()
            client.get_pull.return_value = {**raw, "state": terminal}
            assert '"task_id"' in await open_task.ainvoke(args_new)
            assert context.task.task_id != task_id
            client.get_pull.assert_awaited_once_with(owner="owner", repo="repo", number=34)
            runtime.sandbox.run.assert_not_awaited()
        finally:
            var_child_runnable_config.reset(token)
        async with db.session() as sql:
            previous = await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)
            assert previous.status == terminal
            pull = await sql.get(PullRequest, previous.pull_request_id)
            assert pull.synced_head_sha == raw["head"]["sha"]


@pytest.mark.asyncio
async def test_open_task_and_reject_a_new_task_until_current_is_finished(
    tmp_path: Path,
) -> None:
    async with _database(tmp_path) as (db, user_id):
        context = turn_context(session=db.owner)
        token = var_child_runnable_config.set(
            tool_config(context)
        )
        try:
            opened = await _tool(db, user_id, "openWorkTask").ainvoke(
                {
                    "requirement_summary": "更新模型协议适配文档",
                    "relation": "new",
                    "change_kind": "documentation", "operation": "execute",
                    "title": "模型协议适配文档",
                    "base_ref": "main",
                }
            )
            rejected = await _tool(db, user_id, "openWorkTask").ainvoke(
                {
                    "requirement_summary": "更新无关的部署文档",
                    "relation": "new",
                    "change_kind": "documentation", "operation": "execute",
                }
            )
        finally:
            var_child_runnable_config.reset(token)

        assert '"task_id"' in opened
        assert "当前工作区不能开始新的写代码任务" in rejected
        assert "创建并合并 PR" in rejected
        assert context.task.task_id is not None


@pytest.mark.asyncio
async def test_same_relation_binds_existing_task_and_submissions_accumulate(
    tmp_path: Path,
) -> None:
    async with _database(tmp_path) as (db, user_id):
        context = turn_context(session=db.owner)
        token = var_child_runnable_config.set(
            tool_config(context)
        )
        try:
            opened = await _tool(db, user_id, "openWorkTask").ainvoke(
                {
                    "requirement_summary": "补充接口文档",
                    "relation": "new",
                    "change_kind": "documentation", "operation": "execute",
                    "title": "接口文档",
                    "base_ref": "main",
                }
            )
            task_id = context.task.task_id
            assert task_id is not None

        finally:
            var_child_runnable_config.reset(token)

        # A fresh turn can bind and update the durable task without any prior state.
        context = turn_context(session=db.owner)
        token = var_child_runnable_config.set(
            tool_config(context)
        )
        try:
            rebound = await _tool(db, user_id, "openWorkTask").ainvoke(
                {
                    "requirement_summary": "补充同一接口的边界说明",
                    "relation": "same",
                }
            )
            recorded = await _tool(
                db, user_id, "recordTaskSubmission"
            ).ainvoke(
                {
                    "task_id": task_id,
                    "commit_sha": "a" * 40,
                    "head_sha": "a" * 40,
                    "branch": "feat/api",
                    "base_ref": "main",
                    "summary": "补齐边界处理",
                    "merged_summary": "实现接口并补齐边界处理",
                    "changed_files": ["api.py"],
                    "verification": ["pytest tests/test_api.py"],
                }
            )
        finally:
            var_child_runnable_config.reset(token)

        assert '"task_id"' in opened
        assert f'"task_id": {task_id}' in rebound
        assert "实现接口并补齐边界处理" in recorded
        assert '"changed_files"' in recorded or '"changed_files": [' in recorded
        assert context.task.task_id == task_id
        async with db.session() as session:
            current = await dao.list_repository_tasks(session, session=db.owner, session_repo_id=db.binding_id)
            assert [task.id for task in current] == [task_id]
            assert (current[0].owner, current[0].repo) == ("owner", "repo")
            for platform, name in (("github", "repo"), ("gitee", "another")):
                await add_binding(session, session_id=db.owner.db_id, platform=platform, owner="owner",
                                  name=name, url=f"https://{platform}.com/owner/{name}")
            _, github, another = await list_bindings(session, db.owner.db_id)
            for owner, binding_id in (
                (replace(db.owner, user_id=user_id + 1), db.binding_id),
                (db.owner, github.id), (db.owner, another.id),
            ):
                assert not await dao.list_repository_tasks(session, session=owner, session_repo_id=binding_id)
                assert await dao.update_work_task(
                    session, session=owner, session_repo_id=binding_id, task_id=task_id, status="closed"
                ) is None


@pytest.mark.asyncio
async def test_submission_accepts_local_commit_ahead_of_remote(tmp_path: Path) -> None:
    async with _database(tmp_path) as (db, user_id):
        context = turn_context(session=db.owner)
        token = var_child_runnable_config.set(
            tool_config(context)
        )
        try:
            await _tool(db, user_id, "openWorkTask").ainvoke(
                {
                    "requirement_summary": "补充接口文档",
                    "relation": "new",
                    "change_kind": "documentation", "operation": "execute",
                    "base_ref": "main",
                }
            )
            task_id = context.task.task_id
            assert task_id is not None
            message = await _tool(
                db, user_id, "recordTaskSubmission"
            ).ainvoke(
                {
                    "task_id": task_id,
                    "commit_sha": "a" * 40,
                    "head_sha": "b" * 40,
                    "branch": "feat/api",
                    "base_ref": "main",
                    "summary": "实现",
                    "merged_summary": "实现",
                }
            )
        finally:
            var_child_runnable_config.reset(token)

        assert json.loads(message)["latest_commit_sha"] == "a" * 40
        assert json.loads(message)["latest_head_sha"] == "b" * 40


@pytest.mark.asyncio
async def test_submission_repairs_a_task_that_saved_head_as_base(
    tmp_path: Path,
) -> None:
    async with _database(tmp_path) as (db, user_id):
        context = turn_context(session=db.owner)
        token = var_child_runnable_config.set(
            tool_config(context)
        )
        try:
            await _tool(db, user_id, "openWorkTask").ainvoke(
                {
                    "requirement_summary": "补充检索契约文档",
                    "relation": "new",
                    "change_kind": "documentation", "operation": "execute",
                    "base_ref": "feature/retrieval-result-contract",
                }
            )
            task_id = context.task.task_id
            assert task_id is not None
            recorded = await _tool(
                db, user_id, "recordTaskSubmission"
            ).ainvoke(
                {
                    "task_id": task_id,
                    "commit_sha": "a" * 40,
                    "head_sha": "a" * 40,
                    "branch": "feature/retrieval-result-contract",
                    "base_ref": "main",
                    "summary": "完成实现",
                    "merged_summary": "完成实现",
                }
            )
        finally:
            var_child_runnable_config.reset(token)

        assert '"base_ref": "main"' in recorded
        assert '"branch": "feature/retrieval-result-contract"' in recorded


@pytest.mark.asyncio
async def test_same_relation_repairs_legacy_invalid_base_from_submission(
    tmp_path: Path,
) -> None:
    async with _database(tmp_path) as (db, user_id):
        context = turn_context(session=db.owner)
        token = var_child_runnable_config.set(
            tool_config(context)
        )
        try:
            await _tool(db, user_id, "openWorkTask").ainvoke(
                {
                    "requirement_summary": "补充检索契约文档",
                    "relation": "new",
                    "change_kind": "documentation", "operation": "execute",
                    "base_ref": "main",
                }
            )
            task_id = context.task.task_id
            assert task_id is not None
            await _tool(db, user_id, "recordTaskSubmission").ainvoke(
                {
                    "task_id": task_id,
                    "commit_sha": "a" * 40,
                    "head_sha": "a" * 40,
                    "branch": "feature/retrieval-result-contract",
                    "base_ref": "main",
                    "summary": "完成实现",
                    "merged_summary": "完成实现",
                }
            )
            async with db.session() as session:
                await dao.update_work_task(
                    session,
                    session=db.owner, session_repo_id=db.binding_id,
                    task_id=task_id,
                    base_ref="feature/retrieval-result-contract",
                )
            repaired = await _tool(
                db, user_id, "openWorkTask"
            ).ainvoke(
                {
                    "requirement_summary": "继续修复审查问题",
                    "relation": "same",
                    "base_ref": "",
                }
            )
        finally:
            var_child_runnable_config.reset(token)

        assert '"base_ref": "main"' in repaired


@pytest.mark.asyncio
async def test_same_relation_without_a_task_or_pr_is_rejected(
    tmp_path: Path,
) -> None:
    async with _database(tmp_path) as (db, user_id):
        context = turn_context(session=db.owner)
        token = var_child_runnable_config.set(
            tool_config(context)
        )
        try:
            message = await _tool(
                db, user_id, "openWorkTask"
            ).ainvoke(
                {
                    "requirement_summary": "继续一个不存在的任务",
                    "relation": "same",
                }
            )
        finally:
            var_child_runnable_config.reset(token)

        assert "当前没有可续接的活跃任务" in message
        assert context.task is None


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
                sql, session=db.owner, session_repo_id=db.binding_id, plan_id=plan.id,
            )
            assert task is expected
            assert await dao.get_task_by_id(sql, session=db.owner, task_id=expected.id) is expected
            assert await dao.update_work_task(
                sql, session=db.owner, session_repo_id=db.binding_id, task_id=expected.id, status="closed",
            ) is None
        assert await dao.list_repository_tasks(
            sql, session=db.owner, session_repo_id=db.binding_id,
        ) == [tasks[-1]]


@pytest.mark.asyncio
async def test_same_repository_tasks_require_a_unique_or_explicit_target(tmp_path):
    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            earlier = await dao.create_work_task(
                sql, session=db.owner, session_repo_id=db.binding_id, title="修复付款失败", requirement_summary="修付款", branch="fix/payment",
            )
            later = await dao.create_work_task(
                sql, session=db.owner, session_repo_id=db.binding_id, title="优化列表", requirement_summary="改列表", branch="feature/list",
            )

        tools = {item.name: item for item in build_work_task_tools(WorkTaskContext(db, db.owner, repo_dir="/repo"))}
        context = turn_context(session=db.owner)
        config = tool_config(context)
        candidates = json.loads(await tools["getActiveWorkTask"].ainvoke({}, config=config))
        assert {task["task_id"] for task in candidates["tasks"]} == {earlier.id, later.id}
        args = {"requirement_summary": "继续修复付款失败", "relation": "same"}
        ambiguous = json.loads(await tools["openWorkTask"].ainvoke(args, config=config))
        assert ambiguous["tasks"] == candidates["tasks"]
        assert context.task is None

        selected = json.loads(await tools["openWorkTask"].ainvoke({**args, "task_id": earlier.id}, config=config))
        assert selected["task_id"] == context.task.task_id == earlier.id
        assert selected["branch"] == "fix/payment"
        current = json.loads(await tools["getActiveWorkTask"].ainvoke({}, config=config))
        assert current["task_id"] == earlier.id
        assert "本轮已绑定其他任务" in await tools["openWorkTask"].ainvoke(
            {**args, "task_id": later.id}, config=config,
        )
