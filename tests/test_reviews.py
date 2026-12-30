"""Versioned local/PR reviews and explicit PR delivery authorization."""

from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.runnables.config import var_child_runnable_config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ai_coding_harness.agent.pr_state import PrReviewTarget, PrState
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Base, dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import (
    AgentSession,
    Plan,
    PullRequest,
    SessionRecord,
    SessionRecordDetail,
    User,
)
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.tools import git as git_mod
from ai_coding_harness.tools import review as review_mod
from ai_coding_harness.tools.git import GiteeRepo, build_pr_tools
from ai_coding_harness.tools.review import (
    ReviewContext,
    build_review_tools,
    cleanup_pr_review_snapshots,
    current_code_version,
)
from ai_coding_harness.tools.work_task import WorkTaskContext
from tests.postgres_database import postgres_url
from tests.turn_context import tool_config, turn_context


@asynccontextmanager
async def _database(tmp_path: Path, platform="gitee"):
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
        session.add(User(id=1, username="owner"))
        await session.flush()
        row = AgentSession(public_id=uuid.uuid4(), user_id=1)
        session.add(row)
        await session.flush()
        session_id = row.id
        await add_binding(
            session, session_id=row.id, platform=platform, owner="owner", name="repo", url=f"https://{platform}.com/owner/repo",
        )
        db.owner = Session.from_row(row)
        db.owner.repositories = repository_index(await list_bindings(session, row.id))
        (db.binding_id,) = db.owner.repositories
        db.owner = db.owner.for_repository(db.binding_id)
    try:
        yield db, session_id
    finally:
        await engine.dispose()


async def test_dynamic_pr_tool_resolves_repository_from_current_turn(tmp_path, monkeypatch):
    resolved = []

    class Client:
        async def list_pulls(self, *, owner, repo, state):
            resolved.append((owner, repo, state))
            return []

    monkeypatch.setattr(git_mod, "build_git_client", lambda _settings, repo: (resolved.append(repo.full_name) or Client()))
    async with _database(tmp_path) as (db, sid):
        turn = turn_context(session=db.owner)
        tools = build_pr_tools(Settings(_env_file=None), None, database=db, session_id=sid, dynamic=True, user_id=1)
        get_info = next(item for item in tools if item.name == "get_pr_info")
        result = await get_info.ainvoke({"source": "owner/repo"}, config=tool_config(turn))
        assert "owner/repo 没有符合条件的 PR" in result
        assert resolved == ["owner/repo", ("owner", "repo", "all")]


async def _store(
    db,
    session_id: int,
    *,
    revision: str = "a" * 64,
    findings: list[dict] | None = None,
    stage: str = "local",
    pull_request_id: int | None = None,
):
    async with db.session() as session:
        return await dao.store_review(
            session,
            session_id=session_id,
            plan_id=None,
            pull_request_id=pull_request_id,
            stage=stage,
            base_ref="master",
            base_sha="1" * 40,
            head_ref="feature/review-gate",
            head_sha="2" * 40,
            code_revision=revision,
            summary="review summary",
            report_markdown="# Review\n\nNo structural problems.",
            findings=findings or [],
        )


async def test_store_review_persists_a_replayable_session_record(tmp_path: Path) -> None:
    async with _database(tmp_path) as (db, session_id):
        review, findings = await _store(db, session_id)

        assert review.status == "completed"
        assert review.stage == "local"
        assert findings == []
        async with db.session() as session:
            record = await session.scalar(
                select(SessionRecord).where(SessionRecord.type == "review")
            )
            assert record is not None
            assert record.ref_id == review.id
            detail = await session.get(SessionRecordDetail, record.id)
            assert detail is not None
            assert detail.extra["review"]["review_id"] == review.id
            assert detail.extra["next_action"] == (
                "本地审查完成。下一步由主控按当前任务目标决定继续修改或交付 PR；"
                "创建并合并 PR 后本阶段任务完成。"
            )


async def test_save_review_updates_turn_context_and_reminds_before_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _database(tmp_path) as (db, session_id):
        monkeypatch.setattr(review_mod, "_exec", AsyncMock(return_value=("commit", 0)))
        async with db.session() as sql:
            sql.add(Plan(id=17, session_id=session_id, content="review target"))
        context = turn_context(session=db.owner)
        context.plan.plan_id = 17
        token = var_child_runnable_config.set(tool_config(context))
        try:
            tools = {t.name: t for t in build_review_tools(ReviewContext(
                db, session_id, "gitee", "owner", "repo", "/ai_coding/project/repo", SimpleNamespace(),
            ))}
            tool = tools["save_review"]
            span = {"base_sha": "1" * 40, "head_sha": "2" * 40}
            report = {"report_markdown": "review", "findings": [], **span}
            assert "REVIEW_TARGET_REQUIRED" in await tool.ainvoke(report)
            prepare = tools["prepare_local_review"]
            assert "REVIEW_TARGET_REQUIRED" in await prepare.ainvoke({})
            assert "REPOSITORY_MISMATCH" in await prepare.ainvoke({**span, "session_repo_id": db.binding_id + 1})
            assert "INVALID_ARGUMENTS" in await prepare.ainvoke({"base_sha": span["base_sha"]})
            assert "已固定" in await prepare.ainvoke(span)
            assert "REVIEW_TARGET_REQUIRED" in await tool.ainvoke({**report, "head_sha": "3" * 40})
            assert PrState.restore(context.pr.checkpoint(), None).local_ranges == context.pr.local_ranges
            message = await tool.ainvoke(
                {
                    **span,
                    "report_markdown": "# Review\n\nLooks good.",
                    "findings": [],
                }
            )
        finally:
            var_child_runnable_config.reset(token)

        assert "下一步由主控按当前任务目标决定继续修改或交付 PR" in message
        assert context.pr.review_id is not None
        assert context.pr.review_payload is not None
        assert context.pr.review_payload["plan_id"] == 17
        async with db.session() as session:
            latest = await dao.latest_review(session, session_id=session_id)
            assert latest is not None
            assert latest[0].id == context.pr.review_id


async def test_pr_stage_review_resolves_pull_request_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _database(tmp_path) as (db, session_id):
        pull_id = None
        async with db.session() as session:
            pull = PullRequest(
                session_id=session_id,
                platform="gitee",
                repo_owner="owner",
                repo_name="repo",
                number=12,
                state="open",
            )
            session.add(pull)
            await session.flush()
            pull_id = pull.id

        context = turn_context(session=db.owner)
        context.pr.review_targets[db.owner.target_binding.repository_id, 12] = PrReviewTarget(
            pull_id, "main", "1" * 40, "topic", "2" * 40, "/snapshot",
        )
        tool = next(
            item
            for item in build_review_tools(
                ReviewContext(
                    database=db,
                    session_id=session_id,
                    platform="gitee",
                    owner="owner",
                    repo="repo",
                    repo_dir="/ai_coding/project/repo",
                    backend=SimpleNamespace(),
                )
            )
            if item.name == "save_review"
        )
        message = await tool.ainvoke(
            {
                "report_markdown": "# PR Review\n\nLooks good.",
                "findings": [],
                "stage": "pr",
                "pull_request_number": 12,
            }, config=tool_config(context)
        )

        assert "review_id=" in message
        assert "下一步请检查结论并合并 PR；合并后本阶段任务完成" in message
        async with db.session() as session:
            latest = await dao.latest_review(session, session_id=session_id, stage="pr")
            assert latest is not None
            assert latest[0].pull_request_id == pull_id
            record = await session.scalar(
                select(SessionRecord)
                .where(SessionRecord.type == "review")
                .order_by(SessionRecord.id.desc())
            )
            assert record is not None
            detail = await session.get(SessionRecordDetail, record.id)
            assert detail is not None
            assert detail.extra["next_action"] == (
                "PR 审查完成。下一步请检查结论并合并 PR；合并后本阶段任务完成。"
            )


async def test_review_intent_saves_pinned_pr_without_using_workspace_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_sha, head_sha = "1" * 40, "2" * 40
    client = SimpleNamespace(
        get_pull=AsyncMock(return_value={
            "number": 42,
            "state": "open",
            "base": {"ref": "main", "sha": base_sha},
            "head": {"ref": "feature/fork", "sha": head_sha,
                     "repo": {"full_name": "contributor/repo"}},
        }),
        comment_pr=AsyncMock(return_value={"html_url": "https://example/pull/42#comment"}),
    )
    monkeypatch.setattr(git_mod, "build_git_client", lambda *_args: client)
    execute = AsyncMock(return_value=SimpleNamespace(exit_code=0, output=base_sha))
    backend = SimpleNamespace(aexecute=execute)
    context = turn_context()
    state_token = var_child_runnable_config.set(tool_config(context))
    try:
        async with _database(tmp_path) as (db, session_id):
            context.session = db.owner
            context.runtime = turn_context(task=TaskContext(session_id, db.binding_id, "/test")).runtime
            previous, _ = await _store(db, session_id)
            review_tools = {tool.name: tool for tool in build_review_tools(
                ReviewContext(
                    db, session_id, "gitee", "owner", "repo", "/ai_coding/project/repo",
                    backend, pr_client=client,
                )
            )}
            comment = next(tool for tool in build_pr_tools(
                Settings(), GiteeRepo(owner="owner", repo="repo"), session_id=session_id, database=db,
            ) if tool.name == "comment_pr")
            report = {
                "report_markdown": "# Review", "findings": [],
                "stage": "pr", "pull_request_number": 42,
            }
            assert "REVIEW_TARGET_REQUIRED" in await review_tools["save_review"].ainvoke(report)
            assert "未发布" in await comment.ainvoke({"number": 42, "body": "review"})
            assert not client.comment_pr.called

            prepare = review_tools["prepare_pr_review"]
            summary, retry = await asyncio.gather(
                prepare.ainvoke({"number": 42}), prepare.ainvoke({"number": 42}),
            )
            assert summary == retry
            assert f"{base_sha}...{head_sha}" in summary
            client.get_pull.assert_awaited_once_with(owner="owner", repo="repo", number=42)
            command = execute.call_args.args[0]
            assert "git init --quiet --bare" in command
            assert "https://gitee.com/contributor/repo.git" in command
            assert "/ai_coding/project" not in command and "checkout" not in command
            assert "快照" in await review_tools["save_review"].ainvoke({
                **report, "pull_request_number": 43,
            })
            saved = await review_tools["save_review"].ainvoke(report)
            assert "review_id=" in saved
            assert execute.await_count == 1, "saving must not inspect the live worktree"

            async with db.session() as session:
                latest = await dao.latest_review(session, session_id=session_id, stage="pr")
                assert latest is not None
                reviewed, _ = latest
                assert (reviewed.base_sha, reviewed.head_sha) == (base_sha, head_sha)
                assert reviewed.pull_request_id == context.pr.review_targets[db.owner.target_binding.repository_id, 42].pull_request_id
                local = await dao.latest_review(session, session_id=session_id, stage="local")
                assert local is not None and local[0].id == previous.id
                assert local[0].status == "completed"

            assert "未发布" in await comment.ainvoke({"number": 43, "body": "review"})
            args = {"number": 42, "body": "review", "review_id": reviewed.id}
            snapshot = client.get_pull.return_value
            client.get_pull.side_effect = git_mod.PrLookupError("offline")
            failed = json.loads(await comment.ainvoke(args))
            assert failed["code"] == "PR_SYNC_FAILED" and head_sha in failed["message"]
            client.get_pull.side_effect = None
            for missing in ({}, {"sha": "invalid"}):
                client.get_pull.return_value = {**snapshot, "head": missing}
                failed = json.loads(await comment.ainvoke(args))
                assert failed["code"] == "PR_SYNC_FAILED" and head_sha in failed["message"]
            async with db.session() as session:
                mirror = await session.get(PullRequest, reviewed.pull_request_id)
                assert mirror.head_sha == head_sha
            moved = "3" * 40
            client.get_pull.return_value = {**snapshot, "head": {**snapshot["head"], "sha": moved}}
            blocked = json.loads(await comment.ainvoke(args))
            assert blocked["code"] == "REVIEW_VERSION_MISMATCH"
            assert all(value in blocked["message"] for value in ("#42", head_sha, moved, "重新审查"))
            assert blocked["details"]["reviewed_sha"] == head_sha
            assert blocked["details"]["latest_sha"] == moved
            client.comment_pr.assert_not_awaited()
            assert execute.await_count == 1
            async with db.session() as session:
                original, _ = await dao.get_review(session, session_id=session_id, review_id=reviewed.id)
                assert original.head_sha == head_sha and original.report_markdown == report["report_markdown"]

            # Only the subsequent explicit review request should fetch a new snapshot.
            assert moved in await prepare.ainvoke({"number": 42})
            assert execute.await_count == 2
            assert "review_id=" in await review_tools["save_review"].ainvoke(report)
            new_id = context.pr.reports[db.owner.target_binding.repository_id, 42]
            assert new_id != reviewed.id
            assert "REVIEW_MISMATCH" in await comment.ainvoke(args)
            client.comment_pr.assert_not_awaited()
            assert "已发布" in await comment.ainvoke({**args, "review_id": new_id})
            client.comment_pr.assert_awaited_once_with(number=42, body="review")
            await cleanup_pr_review_snapshots(backend, context.pr)
            cleanup = shlex.split(execute.call_args.args[0])
            assert cleanup[:3] == ["rm", "-rf", "--"]
            assert len(context.pr.review_snapshot_dirs) == 2
            assert set(cleanup[3:]) == context.pr.review_snapshot_dirs
    finally:
        var_child_runnable_config.reset(state_token)


async def test_local_review_uses_only_fixed_commits(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-b", "topic")
    path = tmp_path / "file"

    def commit(value):
        path.write_text(value)
        git("add", "file")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", value)
        return git("rev-parse", "HEAD")

    start, middle, end = (commit(v) for v in ("one", "two", "three"))

    async def execute(command, timeout):
        args = shlex.split(command)
        assert args[:3] == ["git", "-C", str(tmp_path)]
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return SimpleNamespace(output=result.stdout, exit_code=result.returncode)

    async def version(base, head):
        return await current_code_version(
            SimpleNamespace(aexecute=execute), str(tmp_path), base_sha=base, head_sha=head,
        )

    fixed = await version(start, end)
    commit("four")
    path.write_text("staged")
    git("add", "file")
    path.write_text("unstaged")
    (tmp_path / "untracked").touch()
    assert await version(start, end) == fixed
    assert (await version(middle, end)).code_revision != fixed.code_revision
    assert git("show", f"{end}:file") == "three"
    assert "+three" in git("diff", fixed.base_sha, fixed.head_sha)
    assert not fixed.dirty
    for bad in ("", "master", "HEAD", "f" * 40, git("rev-parse", f"{end}:file"), start):
        with pytest.raises(ValueError):
            await version(start, bad)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", [None, "register", "link"])
async def test_create_pr_uses_only_task_and_submission_from_current_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    failure: str | None,
) -> None:
    from ai_coding_harness.agent.middleware.context_inject import PromptContextMiddleware

    monkeypatch.setattr("ai_coding_harness.tools.git.reconcile_git", AsyncMock())
    calls: list[str] = []
    pull_data = {"number": 8, "state": "open", "html_url": "https://example/pr/8",
                 "head": {"ref": "feature/x", "sha": "a" * 40}, "base": {"ref": "master"}}

    class _Client:
        async def find_open_pull(self, *, head, base):
            calls.append("find")
            return pull_data if existing else None

        async def get_pull(self, *, owner, repo, number):
            assert (owner, repo, number) == ("owner", "repo", 8)
            calls.append("verify")
            return pull_data

        async def create_pr(self, *, title, head, base, body):
            assert (head, base) == ("feature/x", "master")
            calls.append("create")
            return pull_data

    async with _database(tmp_path) as (db, session_id):
        async with db.session() as session:
            task = await dao.create_work_task(
                session,
                session=db.owner, session_repo_id=db.binding_id,
                title="task",
                requirement_summary="实现功能",
                base_ref="master",
                branch="feature/x",
            )
            await dao.append_task_submission(
                session,
                session=db.owner, session_repo_id=db.binding_id,
                task_id=task.id,
                commit_sha="a" * 40,
                head_sha="a" * 40,
                branch="feature/x",
                base_ref="master",
                summary="完成实现",
            )
            task_id = task.id
            resumed = AgentSession(public_id=uuid.uuid4(), user_id=1)
            session.add(resumed)
            await session.flush()
            await add_binding(
                session, session_id=resumed.id, platform="gitee", owner="owner", name="repo", url="https://gitee.com/owner/repo",
            )
            other = Session.from_row(resumed)
            other.repositories = repository_index(await list_bindings(session, resumed.id))
            [other_binding] = other.repositories
            other = other.for_repository(other_binding)
            assert await dao.get_task_by_id(session, session=other, task_id=task_id) is None

        monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
        other_tools = build_pr_tools(
            Settings(_env_file=None), GiteeRepo(owner="owner", repo="repo", token="t"),
            database=db, session_id=other.db_id, work_task_ctx=WorkTaskContext(db, other),
        )
        foreign_create = next(item for item in other_tools if item.name == "create_pr")
        denied = await foreign_create.ainvoke({"title": "t", "task_id": task_id, "body": "b"}, config=tool_config(turn_context(session=other, task=TaskContext(other.db_id, other_binding, "/test", task_id=task_id))))
        assert "当前仓库没有任务" in denied
        assert calls == []
        ctx = WorkTaskContext(database=db, session=db.owner)
        tools = build_pr_tools(
            Settings(_env_file=None),
            GiteeRepo(owner="owner", repo="repo", token="t"),
            database=db,
            session_id=session_id,
            work_task_ctx=ctx,
        )
        create = next(item for item in tools if item.name == "create_pr")

        context = turn_context(session=db.owner, task=TaskContext(session_id, db.binding_id, "/test", task_id=task_id))
        current = {"session_repo_id": db.binding_id}
        other_row = {"session_repo_id": db.binding_id + 1}
        context.opened_task = {"task_id": task_id, "repositories": [current, other_row]}
        if failure == "register":
            monkeypatch.setattr(git_mod.PullTracker, "record", AsyncMock(side_effect=ValueError()))
        if failure == "link":
            monkeypatch.setattr(dao, "link_work_task_pull", AsyncMock(side_effect=ValueError()))
        token = var_child_runnable_config.set(tool_config(context))
        try:
            allowed = await create.ainvoke(
                {"title": "t", "task_id": task_id, "body": "b"}
            )
        finally:
            var_child_runnable_config.reset(token)

        if failure:
            assert "失败" in allowed
            assert current == {"session_repo_id": db.binding_id} and not context.pr.number
            assert context.task.pull_request_id is None
            return
        pull_id = context.task.pull_request_id
        assert pull_id
        expected = {"session_repo_id": db.binding_id, "pull_request_id": pull_id, "pr_number": 8, "pr_state": "open"}
        assert current == expected
        current.clear()
        current["session_repo_id"] = db.binding_id
        reused = await create.ainvoke({"title": "t", "task_id": task_id, "body": "b"}, config=tool_config(context))
        assert "直接复用" in reused and current == expected
        assert other_row == {"session_repo_id": db.binding_id + 1}
        request = SimpleNamespace(runtime=SimpleNamespace(context=context, store=None), system_message=None,
                                  override=lambda system_message: system_message.text)
        handler = AsyncMock()
        await PromptContextMiddleware(is_main=False).awrap_model_call(request, handler)
        assert json.dumps(expected, ensure_ascii=False) in handler.await_args.args[0]

        async with db.session() as session:
            task, = await dao.list_repository_tasks(session, session=db.owner, session_repo_id=db.binding_id)
            submissions = await dao.submissions_for(session, task.id)
            assert task.id == task_id
            assert task.status == "active"
            assert len(submissions) == 1
            pull = await session.get(PullRequest, task.repositories[0].pull_request_id)
            assert pull is not None and pull.session_id == session_id
            pull.state = "merged"

        async with db.session() as session:
            assert not await dao.list_repository_tasks(session, session=db.owner, session_repo_id=db.binding_id)
            stored = await dao.get_task_by_id(session, session=db.owner, task_id=task_id)
            assert stored is not None and stored.status == "merged"

    assert ("PR 已存在，直接复用" if existing else "PR 已创建") in allowed
    assert context.pr.number == 8
    assert calls == (["find"] if existing else ["find", "create"]) + ["verify", "verify"]


async def test_pr_first_response_conflict_is_visible_even_if_tip_returns_to_expected():
    initial = {"number": 7, "head": {"ref": "topic", "sha": "b" * 40}}
    fresh = {"number": 7, "head": {"ref": "topic", "sha": "a" * 40}, "base": {"ref": "main"}, "state": "open"}
    tracker = SimpleNamespace(fetch=AsyncMock(return_value=fresh))
    data, issue = await git_mod._verify_delivery_pull(
        tracker, 7, initial, head="topic", base="main", expected="a" * 40, detail="PR #7",
    )
    assert data == fresh and "PR_VERSION_CHANGED" in issue
    assert "b" * 40 in issue and "a" * 40 in issue


@pytest.mark.parametrize("platform", ["github", "gitee"])
@pytest.mark.parametrize("existing", [False, True])
async def test_task_pr_version_checks(tmp_path, monkeypatch, platform, existing):
    expected, moved = "a" * 40, "b" * 40
    async with _database(tmp_path, platform) as (db, sid):
        async with db.session() as sql:
            task = await dao.create_work_task(
                sql, session=db.owner, session_repo_id=db.binding_id, title="task",
                requirement_summary="feature", base_ref="main", branch="topic",
            )
            await dao.append_task_submission(
                sql, session=db.owner, session_repo_id=db.binding_id, task_id=task.id,
                commit_sha=expected, head_sha=expected, branch="topic", base_ref="main", summary="change",
            )
        raw = {"number": 17, "state": "open", "html_url": "https://example.org/pull/17",
               "head": {"ref": "topic", "sha": expected}, "base": {"ref": "main"}}
        changed = {**raw, "head": {"ref": "topic", "sha": moved}}
        client = SimpleNamespace(
            find_open_pull=AsyncMock(return_value=raw if existing else None),
            create_pr=AsyncMock(return_value=raw), get_pull=AsyncMock(return_value=changed),
        )
        monkeypatch.setattr(git_mod, "build_git_client", lambda *_: client)
        check = AsyncMock(side_effect=TimeoutError())
        monkeypatch.setattr(git_mod, "reconcile_git", check)
        tool = next(t for t in build_pr_tools(
            Settings(_env_file=None), db.owner.repo, database=db, session_id=sid,
            work_task_ctx=WorkTaskContext(db, db.owner),
        ) if t.name == "create_pr")
        context = turn_context(session=db.owner, task=TaskContext(sid, db.binding_id, "/test", task_id=task.id))
        async def invoke():
            return await tool.ainvoke({"title": "t", "body": "b", "task_id": task.id}, config=tool_config(context))

        assert expected in await invoke()
        check.side_effect = None
        for tip in ("", moved, expected):
            async with db.session() as sql:
                row = await dao.get_task_repository(sql, session=db.owner, session_repo_id=db.binding_id, task_id=task.id)
                row.latest_head_sha = tip
            if tip != expected:
                result = await invoke()
                assert expected in result and (tip or "分支不存在") in result
                client.find_open_pull.assert_not_awaited()
                client.create_pr.assert_not_awaited()
        assert check.await_args.kwargs["expected_commit"] == expected
        if platform == "github":
            client.get_pull.side_effect = git_mod.PrLookupError("unavailable")
        result = await invoke()
        assert expected in result and "#17" in result and "请用户确认" in result
        assert ("PR_VERSION_UNKNOWN" if platform == "github" else moved) in result
        assert context.task.pull_request_id and not context.pr.number
        async with db.session() as sql:
            pull = await sql.get(PullRequest, context.task.pull_request_id)
            assert pull.head_sha == ("" if platform == "github" else moved)
            assert pull.synced_head_sha == expected
        client.get_pull.side_effect = None
        assert moved in await invoke()
        client.get_pull.return_value = raw
        assert "直接复用" in await invoke()
        client.get_pull.side_effect = git_mod.PrLookupError("unavailable")
        result = await invoke()
        assert expected in result and "PR_VERSION_UNKNOWN" in result
        assert client.create_pr.await_count == int(not existing)
        client.find_open_pull.assert_awaited_once()


async def test_create_pr_rejects_task_and_submission_ref_mismatch_before_remote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setattr("ai_coding_harness.tools.git.reconcile_git", AsyncMock())
    calls: list[str] = []

    class _Client:
        async def find_open_pull(self, *, head, base):
            calls.append(f"find:{head}:{base}")

    async with _database(tmp_path) as (db, session_id):
        async with db.session() as session:
            task = await dao.create_work_task(
                session,
                session=db.owner, session_repo_id=db.binding_id,
                title="task",
                requirement_summary="实现功能",
                base_ref="main",
                branch="feature/x",
            )
            await dao.append_task_submission(
                session,
                session=db.owner, session_repo_id=db.binding_id,
                task_id=task.id,
                commit_sha="a" * 40,
                head_sha="a" * 40,
                branch="feature/x",
                base_ref="main",
                summary="完成实现",
            )
            # 模拟旧版本留下的坏数据：base 被写成了 head。
            task.repositories[0].base_ref = "feature/x"
            task_id = task.id

        monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
        ctx = WorkTaskContext(
            database=db,
            session=db.owner,
        )
        create = next(
            item
            for item in build_pr_tools(
                Settings(_env_file=None),
                GiteeRepo(owner="owner", repo="repo", token="t"),
                database=db,
                session_id=session_id,
                work_task_ctx=ctx,
            )
            if item.name == "create_pr"
        )
        context = turn_context(session=db.owner, task=TaskContext(session_id, db.binding_id, "/test", task_id=task_id))
        token = var_child_runnable_config.set(tool_config(context))
        try:
            message = await create.ainvoke(
                {"title": "t", "task_id": task_id, "body": "b"}
            )
        finally:
            var_child_runnable_config.reset(token)

        assert "任务记录与最新 submission 的 branch/base 不一致" in message
        assert calls == []


async def test_create_pr_rejects_identical_head_and_base_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _Client:
        async def find_open_pull(self, *, head, base):
            calls.append("find")

    monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
    create = next(
        item
        for item in build_pr_tools(
            Settings(_env_file=None),
            GiteeRepo(owner="owner", repo="repo", token="t"),
        )
        if item.name == "create_pr"
    )
    message = await create.ainvoke(
        {
            "title": "t",
            "body": "b",
            "head": "feature/x",
            "base": "feature/x",
        }
    )

    assert "head 与 base 不能相同" in message
    assert calls == []


async def test_multi_repo_review_isolation_lookup_comment_and_resume(tmp_path, monkeypatch):
    from ai_coding_harness.server.turn.continuation import TurnContinuation
    from ai_coding_harness.session.workspace import Workspace

    async def get_pull(**kwargs):
        return {
            "number": kwargs["number"], "state": "open",
            "base": {"ref": "main", "sha": "1" * 40},
            "head": {"ref": "feature/a", "sha": "2" * 40},
        }

    client = SimpleNamespace(get_pull=get_pull, comment_pr=AsyncMock(return_value={"html_url": "ok"}))
    monkeypatch.setattr(git_mod, "build_git_client", lambda *_: client)
    backend = SimpleNamespace(aexecute=AsyncMock(return_value=SimpleNamespace(exit_code=0, output="")))
    settings = Settings(_env_file=None)
    async with _database(tmp_path) as (db, session_id):
        async with db.session() as sql:
            await add_binding(sql, session_id=session_id, platform="gitee", owner="owner",
                              name="other", url="https://gitee.com/owner/other")
            db.owner.set_repositories(await list_bindings(sql, session_id))
        a, b = db.owner.repositories
        turn = turn_context(session=db.owner)
        tools = {t.name: t for t in build_review_tools(ReviewContext(
            db, session_id, "", "", "", "", backend, settings=settings, dynamic=True, user_id=1,
        ))}
        comment = next(t for t in build_pr_tools(
            settings, None, database=db, session_id=session_id, dynamic=True, user_id=1,
        ) if t.name == "comment_pr")
        for k in (a, b):
            turn.resources[None, k] = (
                db.owner.for_repository(k), Workspace(None, backend, TaskContext(session_id, k, f"/repo/{k}")),
            )
        token = var_child_runnable_config.set(tool_config(turn))
        try:
            async def save(k, n):
                with turn.use_resource((None, k)):
                    assert "已固定" in await tools["prepare_pr_review"].ainvoke({"number": n, "session_repo_id": k})
                    text = await tools["save_review"].ainvoke({
                        "stage": "pr", "session_repo_id": k, "pull_request_number": n,
                        "report_markdown": f"report-{k}-{n}", "findings": [],
                    })
                    assert "review_id=" in text, text
                    return turn.pr.reports[db.owner.get_repository(k).repository_id, n]

            one, two = await asyncio.gather(save(a, 42), save(b, 42))
            three = await save(a, 43)
            assert len({one, two, three}) == 3
            from langchain_core.messages import ToolMessage
            from langgraph.prebuilt.tool_node import ToolCallRequest

            from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
            from ai_coding_harness.safety.policy import policy_for

            middleware = BoundaryMiddleware(policy_for("reviewer"), settings=settings, policy_role="reviewer")
            prepare = AsyncMock(return_value=(None, a))
            turn.binding_service = SimpleNamespace(prepare=prepare)
            snapshot = turn.repository_pr[a].review_targets[db.owner.get_repository(a).repository_id, 42]
            command = f"git -C {snapshot.snapshot_dir} diff --stat {snapshot.base_sha}...{snapshot.head_sha}"

            async def inspect(cmd, k):
                request = ToolCallRequest(
                    tool_call={"name": "execute", "id": "c", "args": {"command": cmd, "session_repo_id": k}},
                    tool=None, runtime=SimpleNamespace(context=turn), state={},
                )
                handler = AsyncMock(return_value=ToolMessage(content="ok", tool_call_id="c"))
                result = await middleware.awrap_tool_call(request, handler)
                return result.status

            assert await inspect(command, a) == "success"
            assert await inspect(command, b) == "error"
            assert await inspect(f"git -C {snapshot.snapshot_dir} commit -m no", a) == "error"
            assert await inspect(f"git -C {snapshot.snapshot_dir} push", a) == "error"
            assert await inspect("git -C /tmp/other diff", a) == "error"
            assert len(set.union(*(s.review_snapshot_dirs for s in turn.repository_pr.values()))) == 3
            get = tools["getReview"]
            result = json.loads(await get.ainvoke({"review_id": one}))
            assert result["report_markdown"] == f"report-{a}-42"
            assert result["head_sha"] == "2" * 40 and result["repository_id"] == db.owner.get_repository(a).repository_id
            assert result["pr_number"] == 42 and result["task_id"] is None
            assert json.loads(await get.ainvoke({}))["review_id"] == three
            assert json.loads(await get.ainvoke({"session_repo_id": b}))["review_id"] == two
            assert json.loads(await get.ainvoke({"session_repo_id": b, "review_id": one}))["code"] == "REVIEW_NOT_FOUND"
            async with db.session() as sql:
                other_session = AgentSession(public_id=uuid.uuid4(), user_id=1)
                sql.add(other_session)
                await sql.flush()
                other_id = other_session.id
            foreign, _ = await _store(db, other_id)
            assert json.loads(await get.ainvoke({"review_id": foreign.id}))["code"] == "REVIEW_NOT_FOUND"
            collector = SimpleNamespace(
                snapshot=lambda: SimpleNamespace(text="", parts=[], run_events=[]),
                run_log=SimpleNamespace(usage_snapshot=dict),
            )
            saved = TurnContinuation.capture(turn, collector, ())
            resumed = TurnContinuation.from_details(json.loads(json.dumps(saved.to_details()))).restore_context(
                db.owner, turn.runtime, message="继续",
            )
            assert resumed.repository_pr == turn.repository_pr
            corrupted = json.loads(json.dumps(saved.to_details()))
            corrupted["state"]["repository_pr"][str(a)]["reports"][0][0] = db.owner.get_repository(b).repository_id
            with pytest.raises(ValueError, match="仓库已变化"):
                TurnContinuation.from_details(corrupted).repository_states(db.owner)
            resumed.resources.update(turn.resources)
        finally:
            var_child_runnable_config.reset(token)
        token = var_child_runnable_config.set(tool_config(resumed))
        try:
            args = {"number": 42, "body": "review", "review_id": one, "session_repo_id": a}
            assert "未发布" in await comment.ainvoke({**args, "session_repo_id": b})
            assert "未发布" in await comment.ainvoke({**args, "number": 43})
            assert "未发布" in await comment.ainvoke({**args, "review_id": None})
            client.comment_pr.assert_not_called()
            assert "已发布" in await comment.ainvoke(args)
            client.comment_pr.assert_awaited_once_with(number=42, body="review")
        finally:
            var_child_runnable_config.reset(token)
