"""Real source refs, with independent clones and linked task checkouts."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ai_coding_harness.db import dao
from ai_coding_harness.server.pr_workspace import check_source
from ai_coding_harness.server.task_git import TaskGit
from tests.git_repo import GIT, git, requires_git


@pytest.fixture(params=[False, True], ids=["linked", "external"])
def source(tmp_path, request):
    return make_source(tmp_path, external=request.param)


def make_source(tmp_path, *, external, task_id=1, repo_id=7):
    shell = Path(GIT).resolve().parents[1] / "bin/sh.exe"
    shell = str(shell) if shell.exists() else shutil.which("sh")
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-qb", "main")
    git(remote, "commit", "--allow-empty", "-qm", "A")
    base = git(remote, "rev-parse", "HEAD").strip()
    branch = "topic" if external else f"harness/task-{task_id}-repo-{repo_id}"
    git(remote, "branch", branch)
    task = tmp_path / f"tasks/{task_id}/{repo_id}"
    repo = tmp_path / f"repos/repo-{repo_id}"
    if external:
        git(tmp_path, "clone", "-qb", branch, remote.as_uri(), task.as_posix())
    else:
        git(tmp_path, "clone", "-q", remote.as_uri(), repo.as_posix())
        git(repo, "worktree", "add", "-qb", branch, task.as_posix(), base)
    git(remote, "switch", "-q", branch)

    async def run(command, **kwargs):
        root = tmp_path.as_posix()
        if tmp_path.drive:
            root = "/" + root[0].lower() + root[2:]
        return await asyncio.to_thread(subprocess.run, [shell, "-s"], cwd=tmp_path, check=False, text=True,
                                       input=command.replace("/project/", root + "/"), capture_output=True)

    async def execute(*args, **kwargs):
        proc = await run(*args, **kwargs)
        return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    guard = TaskGit(f"/project/tasks/{task_id}/{repo_id}", task_id, repo_id, branch, remote.as_uri(), base, external)
    return remote, task, guard, SimpleNamespace(run=execute)


@requires_git
async def test_source_relations_and_races(source):
    remote, task, guard, sandbox = source
    base = guard.base

    async def check(tip, previous=base, **kwargs):
        return await check_source(sandbox, guard, tip, previous, **kwargs)

    (task / "local").write_text("keep")
    assert (await check(base)).relation == "equal"
    (remote / "upstream").write_text("B")
    git(remote, "add", ".")
    git(remote, "commit", "-qm", "B")
    tip = git(remote, "rev-parse", "HEAD").strip()
    with pytest.raises(ValueError, match="变化"):
        await check(base)
    assert (await check(tip)).relation == "dirty"
    assert (task / "local").read_text() == "keep"
    (task / "local").unlink()
    assert (await check(tip)).relation == "behind"
    assert not (task / "upstream").exists()
    result = await check(tip, advance_from=base)
    assert result.relation == "advanced" and result.local == tip
    assert (task / "upstream").read_text() == "B"
    git(task, "commit", "--allow-empty", "-qm", "local")
    local = git(task, "rev-parse", "HEAD").strip()
    assert (await check(tip, tip)).relation == "ahead"
    git(remote, "commit", "--allow-empty", "-qm", "other")
    other = git(remote, "rev-parse", "HEAD").strip()
    assert (await check(other, tip)).relation == "diverged"
    git(remote, "switch", "-q", "main")
    git(remote, "branch", "-f", guard.branch, base)
    with pytest.raises(ValueError, match="回退"):
        await check(base, tip)
    git(remote, "commit", "--allow-empty", "-qm", "rewrite")
    git(remote, "branch", "-f", guard.branch, "HEAD")
    with pytest.raises(ValueError, match="改写"):
        await check(git(remote, "rev-parse", "HEAD").strip(), tip)
    git(remote, "branch", "-D", guard.branch)
    with pytest.raises(ValueError):
        await check(tip, tip)
    assert git(task, "rev-parse", "HEAD").strip() == local


@requires_git
async def test_binding_preserves_watermark_across_poll_and_resume(source, tmp_path):
    from ai_coding_harness.config import Settings
    from ai_coding_harness.server.pull_tracking import PullTracker
    from ai_coding_harness.server.turn.task_target import WorkTarget, bind_work_target
    from ai_coding_harness.session.workspace import WorkspaceManager
    from tests.test_work_tasks import _database

    remote, task, guard, sandbox = source
    async with _database(tmp_path) as (db, _):
        session = db.owner
        raw = {"number": 3, "state": "open", "base": {"ref": "main", "sha": guard.base},
               "head": {"ref": guard.branch, "sha": guard.base, "repo": {"full_name": "owner/repo"}}}
        tracker = PullTracker(None, db, session.repo, session.db_id, SimpleNamespace(get_pull=AsyncMock(return_value=raw)))
        pull = await tracker.record(raw, source="external" if guard.external else "agent", mark_synced=not guard.external)
        if guard.external:
            task.rename(tmp_path / "original-clone")
        async with db.session() as sql:
            parent = await dao.create_work_task(sql, session=session, session_repo_id=db.binding_id, title="PR",
                                                requirement_summary="sync", branch=guard.branch, base_ref="main",
                                                pull_request_id=pull.id)
            row, = parent.repositories
            if not guard.external:
                row.base_commit, row.prepared = guard.base, True
            task_id = parent.id
            rid = session.target_binding.repository_id
            if not guard.external and (task_id, rid) != (1, 7):
                branch = f"harness/task-{task_id}-repo-{rid}"
                git(remote, "branch", "-m", branch)
                git(task, "branch", "-m", branch)
                raw["head"]["ref"] = row.branch = branch

        async def run(command, **kwargs):
            script = command.replace(session.repo.web_url, guard.url)
            script = script.replace(f"/tasks/{task_id}/{rid}", "/tasks/1/7").replace(f"/repos/repo-{rid}", "/repos/repo-7")
            return await sandbox.run(script)

        runtime = SimpleNamespace(sandbox=SimpleNamespace(run=run))
        manager = SimpleNamespace(workspaces=WorkspaceManager(
            settings=Settings(_env_file=None, sandbox_project_dir="/project"), database=db, store=None, safety=None,
        ))
        manager.workspaces.pull_tracker = lambda _: tracker
        target = WorkTarget(task_id=task_id, session_repo_id=db.binding_id, operation="execute")

        async def bind(saved=None):
            _, workspace = await bind_work_target(manager, db, None, session, runtime, target, saved=saved)
            return workspace

        initial = await bind()
        saved = initial.task.checkpoint()
        raw["base"]["sha"] = "c" * 40
        assert (await bind()).source.relation == "equal"
        git(remote, "commit", "--allow-empty", "-qm", "advanced")
        tip = raw["head"]["sha"] = git(remote, "rev-parse", "HEAD").strip()
        assert (await tracker.record(raw)).synced_head_sha == guard.base
        with pytest.raises(ValueError, match="审批失效"):
            await bind(saved)
        assert git(task, "rev-parse", "HEAD").strip() == guard.base
        from ai_coding_harness.agent.middleware.coder_source import CoderSourceMiddleware
        from ai_coding_harness.agent.middleware.repository_access import resolve_resource
        from tests.test_work_tasks import _context

        turn = _context(db, manager)
        turn.base_workspace = session, runtime
        turn.task_id = task_id
        service = turn.binding_service
        turn.opened_task = await service.snapshot(session, task_id)
        key = task_id, db.binding_id
        turn.resources[key] = session, initial
        settings = Settings(_env_file=None, sandbox_project_dir="/project")
        middleware = CoderSourceMiddleware()
        sync = manager.workspaces.sync_source = AsyncMock(wraps=manager.workspaces.sync_source)

        async def read():
            return await resolve_resource(turn, settings, "coder", "read_file", {
                "session_repo_id": db.binding_id, "file_path": "README",
            }, check_under_lock=True)

        # An approval resume may skip the agent entry hook.
        turn.resumed_source = key, saved["source_sha"]
        with pytest.raises(ValueError, match="审批失效"):
            await read()
        assert git(task, "rev-parse", "HEAD").strip() == guard.base
        turn.resumed_source = None
        sync.reset_mock()
        await middleware.abefore_agent({}, SimpleNamespace(context=turn))
        sync.assert_not_awaited()
        assert await asyncio.gather(read(), read()) == [key, key]
        await read()
        sync.assert_awaited_once()
        advanced = turn.resources[key][1]
        assert advanced.source.relation == "advanced" and advanced.task.source_sha == tip
        assert advanced.details["base_commit"] == guard.base
        assert (await tracker.record(raw)).synced_head_sha == tip
        assert advanced.task.source_sha != initial.task.source_sha
        await middleware.abefore_agent({}, SimpleNamespace(context=turn))
        raw["head"]["repo"]["full_name"] = "fork/repo"
        with pytest.raises(ValueError, match="来源仓库"):
            await read()
        raw["head"]["repo"]["full_name"] = "owner/repo"
        await read()
        assert sync.await_count == 3
        assert turn.resources[key][1].source.relation == "equal"
        git(remote, "switch", "main")
        git(remote, "branch", "-f", raw["head"]["ref"], guard.base)
        raw["head"]["sha"] = guard.base
        await tracker.record(raw)
        with pytest.raises(ValueError, match="回退"):
            await bind()
        if guard.external:
            task.rename(tmp_path / "preserved")
            with pytest.raises(ValueError, match="目录缺失"):
                await bind()
            assert not task.exists()


async def test_write_gate_and_push_recheck(monkeypatch):
    from langchain.agents.middleware import ToolCallRequest
    from langchain_core.messages import ToolMessage

    from ai_coding_harness.agent.middleware import boundary
    from ai_coding_harness.safety.policy import policy_for
    from ai_coding_harness.server.pr_workspace import SourceState
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.session.workspace import Workspace
    from tests.turn_context import turn_context

    tip = "b" * 40
    task = TaskContext(1, 2, "/project/tasks/3/4", task_id=3, branch="topic", pull_request_id=5, source_sha=tip)
    turn = turn_context()
    service = turn.binding_service = SimpleNamespace(check_remote=AsyncMock())
    guard = SimpleNamespace(check=AsyncMock())
    monkeypatch.setattr(boundary.TaskGit, "bound", lambda *_: guard)
    monkeypatch.setattr(boundary, "reconcile_git", AsyncMock(return_value={"latest_commit_sha": "", "latest_head_sha": tip}))
    middleware = boundary.BoundaryMiddleware(policy_for("coder"))
    handler = AsyncMock(return_value=ToolMessage(content="remote rejected", status="error", tool_call_id="id"))

    async def call(relation, command):
        turn.runtime = Workspace(None, None, task, source=SourceState(relation, "a"*40, tip))
        request = ToolCallRequest(tool_call={"id": "id", "name": "execute", "args": {"command": command}},
                                  tool=None, state=None, runtime=SimpleNamespace(context=turn))
        return await middleware.awrap_tool_call(request, handler)

    for relation in ("dirty", "diverged"):
        assert "PR_SYNC_BLOCKED" in (await call(relation, "touch file")).text
        assert "PR_SYNC_BLOCKED" in (await call(relation, "git push origin topic")).text
        assert "PR_SYNC_BLOCKED" in (await call(relation, "git merge other")).text
    handler.assert_not_awaited()
    approval = AsyncMock(return_value=ToolMessage(content="approval", tool_call_id="id"))
    monkeypatch.setattr(middleware, "_approval_result", approval)
    assert (await call("diverged", "git merge " + tip)).text == "approval"
    assert approval.await_args.kwargs["decision"].risk == "pr_source_merge"
    service.check_remote.side_effect = [ValueError("changed"), SourceState("behind", "a"*40, "c"*40)]
    assert (await call("ahead", "git push origin topic")).status == "error"
    handler.assert_not_awaited()
    service.check_remote.side_effect = [SourceState("ahead", "a"*40, tip), SourceState("diverged", "a"*40, "c"*40)]
    result = await call("ahead", "git push origin topic")
    assert result.status == "error" and "分叉" in result.text
    assert service.check_remote.await_args.kwargs == {"observe": True}
    handler.assert_awaited_once()


async def test_coder_only_checks_accessed_repositories_and_scopes_records_to_grant(tmp_path):
    from ai_coding_harness.agent.coder_target import TaskGrant, active_coder_target
    from ai_coding_harness.agent.middleware.coder_source import CoderSourceMiddleware
    from ai_coding_harness.agent.middleware.repository_access import resolve_resource
    from ai_coding_harness.config import Settings
    from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
    from ai_coding_harness.server.pr_workspace import SourceState
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.session.workspace import Workspace
    from tests.test_work_tasks import _context, _database

    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            await add_binding(sql, session_id=db.owner.db_id, platform="gitee", owner="owner",
                              name="frontend", url="https://gitee.com/owner/frontend")
            db.owner.set_repositories(await list_bindings(sql, db.owner.db_id))
        settings = Settings(_env_file=None)
        workspaces = SimpleNamespace(sync_source=AsyncMock(side_effect=lambda scoped, workspace, **kw: workspace))
        turn = _context(db, SimpleNamespace(workspaces=workspaces))
        turn.task_id = 10
        turn.runtime.sandbox = SimpleNamespace(id="sandbox", generation=1)
        turn.runtime.credential_version = 1
        a, b = db.owner.repositories
        rows = {}
        for key, binding in db.owner.repositories.items():
            rows[key] = {
                "session_repo_id": key, "repository_id": binding.repository_id, "prepared": True, "branch": "topic",
                "base_ref": "main", "worktree": f"{settings.sandbox_project_dir}/tasks/10/{binding.repository_id}",
                "pull_request_id": key + 10, "pr_state": "open",
            }
        turn.opened_task = {"task_id": 10, "repositories": list(rows.values()), "plan_id": None}
        turn.binding_service.snapshot = AsyncMock(return_value=turn.opened_task)

        async def bind(manager, database, records, session, runtime, target):
            key = target.session_repo_id
            task = TaskContext(session.db_id, key, rows[key]["worktree"], task_id=10, branch="topic",
                               base_ref="main", operation="execute", pull_request_id=key + 10, source_sha="a" * 40)
            source = SourceState("equal", "a" * 40, "a" * 40)
            return session.for_repository(key), Workspace(runtime.sandbox, object(), task, source=source)

        turn.binding_service._bind_fn = AsyncMock(side_effect=bind)

        async def read(key):
            return await resolve_resource(turn, settings, "coder", "ls", {"session_repo_id": key}, check_under_lock=True)

        middleware = CoderSourceMiddleware()
        for index in range(2):
            grant = TaskGrant.capture(turn)
            token = active_coder_target.set(grant)
            try:
                await middleware.abefore_agent({}, SimpleNamespace(context=turn))
                assert not grant.source_checks
                await asyncio.gather(read(a), read(a))
                assert grant.source_checks == {(10, a): a + 10}
                assert workspaces.sync_source.await_count == index
                assert (10, b) not in turn.resources
                if index:
                    await read(b)
                    assert grant.source_checks[10, b] == b + 10
            finally:
                active_coder_target.reset(token)
        assert turn.binding_service._bind_fn.await_count == 2


async def test_get_review_preserves_history_without_invalidating_workspace(tmp_path):
    from ai_coding_harness.server.pr_workspace import SourceState
    from ai_coding_harness.tools.review import ReviewContext, build_review_tools
    from tests.test_work_tasks import _context, _database
    from tests.turn_context import tool_config

    async with _database(tmp_path) as (db, _):
        session, key = db.owner, db.binding_id
        turn = _context(db)
        turn.task_id = 10
        original = {
            "review_id": 8, "task_id": 10, "session_repo_id": key, "pull_request_id": 9,
            "head_sha": "c" * 40, "report_markdown": "C only",
            "findings": [{"finding_id": 1, "title": "fixed in D"}, {"finding_id": 2, "title": "still open"}],
        }
        source = SourceState("equal", "d" * 40, "d" * 40)
        turn.resources[10, key] = session, SimpleNamespace(source=source, task=SimpleNamespace(pull_request_id=9))
        with patch.object(dao, "read_session_review", AsyncMock(return_value=original)):
            for coding in (False, True):
                ctx = ReviewContext(db, session.db_id, "", "", "", "", None, coding=coding)
                get = next(t for t in build_review_tools(ctx) if t.name == "getReview")
                report = json.loads(await get.ainvoke({"review_id": 8}, config=tool_config(turn)))
                if not coding:
                    assert report == original
                    continue
                assert report["head_sha"] == "c" * 40 and report["report_markdown"] == "C only"
                assert report["findings"] == original["findings"] and "repair_basis" not in original
                assert report["repair_basis"]["last_checked_pr_head"] == "d" * 40
                assert report["repair_basis"]["reviewed_sha"] == "c" * 40
                assert turn.resources[10, key][1].source is source
