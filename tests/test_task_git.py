"""A cached binding must not authorize work in a switched checkout."""

import asyncio
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolMessage

from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.config import Settings
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.pr_workspace import check_source
from ai_coding_harness.server.task_git import TaskGit, WorkspaceMismatch
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import WorkspaceManager
from tests.git_repo import GIT, git, requires_git
from tests.test_work_tasks import _context, _database, _invoke


@pytest.fixture
async def linked(tmp_path, request):
    git_shell = Path(GIT).resolve().parent.parent / "bin" / "sh.exe"
    shell = str(git_shell) if git_shell.is_file() else shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell unavailable")
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "commit", "--allow-empty", "-qm", "base")
    if getattr(request, "param", None) == "bare":
        seed = tmp_path / "seed"
        origin.rename(seed)
        git(tmp_path, "clone", "--bare", seed.as_posix(), origin.as_posix())
    root = tmp_path.as_posix()
    if tmp_path.drive:
        root = "/" + root[0].lower() + root[2:]
    async with _database(tmp_path) as (database, _):
        settings = Settings(_env_file=None)
        manager = SimpleNamespace(workspaces=WorkspaceManager(
            settings=settings, database=database, store=None, safety=None,
        ))

        async def run(command, **kwargs):
            script = command.replace(database.owner.repo.web_url, origin.as_uri())
            script = script.replace(str(settings.sandbox_project_dir), root)
            script = script.replace("python3 -I", shlex.quote(Path(sys.executable).as_posix()) + " -I")
            assert "https://" not in script
            proc = await asyncio.to_thread(
                subprocess.run, [shell, "-s"], input=script, cwd=tmp_path, check=False,
                capture_output=True, text=True, timeout=30,
            )
            return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

        runtime = SandboxRuntime(sandbox=SimpleNamespace(run=run), backend=object())
        turn = _context(database, manager)
        turn.runtime = runtime
        turn.base_workspace = database.owner, runtime
        key = database.binding_id
        opened = await _invoke(database, turn, "openWorkTask", target={
            "document": {"session_repo_ids": [key], "requirement": "docs"},
        })
        resource = await turn.binding_service.prepare(turn, key)
        guard = TaskGit.bound(*turn.resources[resource])
        checkout = tmp_path / "tasks" / str(opened["task_id"]) / str(guard.repository_id)
        middleware = BoundaryMiddleware(policy_for("coder", settings), settings=settings, database=database)
        yield turn, guard, checkout, runtime, middleware


@requires_git
@pytest.mark.parametrize("linked", ["bare"], indirect=True)
async def test_reopen_preserves_work_and_missing_checkout_never_reinitializes(linked):
    first, guard, checkout, runtime, middleware = linked
    db = middleware._database
    key = db.binding_id
    saved = first.resources[(guard.task_id, key)][1].task.checkpoint()
    (checkout / "staged").write_text("index")
    git(checkout, "add", "staged")
    (checkout / "staged").write_text("working")
    (checkout / "draft").write_text("untracked")
    origin = checkout.parents[2] / "origin"
    assert git(origin, "rev-parse", "--is-bare-repository").strip() == "true"

    # Rebuild the runtime and binding service without carrying the first turn's cache.
    settings = Settings(_env_file=None)
    manager = SimpleNamespace(workspaces=WorkspaceManager(
        settings=settings, database=db, store=None, safety=None,
    ))
    later = _context(db, manager)
    sandbox = SimpleNamespace(run=AsyncMock(wraps=runtime.sandbox.run))
    later.runtime = SandboxRuntime(sandbox=sandbox, backend=object())
    later.base_workspace = db.owner, later.runtime
    await _invoke(db, later, "openWorkTask", target={"task_id": guard.task_id})
    resource = await later.binding_service.prepare(later, key)
    assert TaskGit.bound(*later.resources[resource]) == guard
    await later.binding_service.restore(db.owner, later.runtime, saved)
    assert git(checkout, "show", ":staged").strip() == "index"
    assert (checkout / "staged").read_text() == "working"
    assert (checkout / "draft").read_text() == "untracked"

    moved = checkout.with_name("preserved")
    checkout.rename(moved)
    sandbox.run.reset_mock()
    with pytest.raises(ValueError, match="工作区"):
        await later.binding_service.prepare(later, key)
    assert resource not in later.resources
    with pytest.raises(ValueError, match="工作区"):
        await later.binding_service.restore(db.owner, later.runtime, saved)
    with pytest.raises(ValueError, match="工作区"):
        await later.binding_service.prepare(later, key)
    assert not checkout.exists() and (moved / "draft").read_text() == "untracked"
    assert all("git clone" not in call.args[0] for call in sandbox.run.await_args_list)


@requires_git
async def test_switched_cache_blocks_tools_resume_and_reopen(linked):
    turn, guard, checkout, runtime, middleware = linked
    key = turn.base_workspace[0].target_binding.id
    task = turn.resources[(turn.task_id, key)][1].task
    saved = task.checkpoint()
    git(checkout, "switch", "-c", "other")
    (checkout / "draft").write_text("keep")
    handler = AsyncMock()
    for name, args in [
        ("edit_file", {"file_path": task.repo_dir + "/draft"}),
        ("execute", {"command": "pwd"}),
        ("execute", {"command": "git commit -m docs"}),
        ("execute", {"command": "git push origin " + guard.branch}),
    ]:
        request = ToolCallRequest(
            tool_call={"id": "call", "name": name, "args": args}, tool=None, state=None,
            runtime=SimpleNamespace(context=turn),
        )
        result = await middleware.awrap_tool_call(request, handler)
        assert result.status == "error" and "other" in result.text and "本地修改" in result.text, result.text
    handler.assert_not_called()
    with pytest.raises(WorkspaceMismatch, match="other"):
        await turn.binding_service.restore(turn.base_workspace[0], runtime, saved)
    assert (checkout / "draft").read_text() == "keep"
    assert git(checkout, "branch", "--show-current").strip() == "other"


@requires_git
async def test_post_check_and_unsafe_remote(linked):
    turn, guard, checkout, runtime, middleware = linked
    request = ToolCallRequest(
        tool_call={"id": "call", "name": "execute", "args": {"command": "make test"}},
        tool=None, state=None, runtime=SimpleNamespace(context=turn),
    )

    async def switch(_):
        git(checkout, "switch", "--detach")
        return ToolMessage(content="done", tool_call_id="call")

    result = await middleware.awrap_tool_call(request, switch)
    assert result.status == "error" and "detached" in result.text
    git(checkout, "switch", guard.branch)
    await guard.check(runtime.sandbox, {"fetch"})
    git(checkout, "config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
    with pytest.raises(WorkspaceMismatch, match="配置"):
        await guard.check(runtime.sandbox, {"fetch"})
    git(checkout, "remote", "set-url", "--push", "origin", "other")
    with pytest.raises(WorkspaceMismatch, match="推送地址"):
        await guard.check(runtime.sandbox)


@requires_git
async def test_controlled_merge_allows_edits_but_blocks_delivery(linked):
    _, guard, checkout, runtime, _ = linked
    git(checkout, "switch", "-c", "other")
    (checkout / "conflict").write_text("other")
    git(checkout, "add", "conflict")
    git(checkout, "commit", "-qm", "other")
    git(checkout, "switch", guard.branch)
    (checkout / "conflict").write_text("mine")
    git(checkout, "add", "conflict")
    git(checkout, "commit", "-qm", "mine")
    tip = git(checkout, "rev-parse", "other").strip()
    git(checkout, "push", "origin", f"other:refs/heads/{guard.branch}")
    git(checkout, "merge", "other", check=False)
    assert git(checkout, "ls-files", "-u")
    await guard.check(runtime.sandbox, {"add"})
    assert (await check_source(runtime.sandbox, guard, tip, guard.base)).relation == "resolving"
    with pytest.raises(WorkspaceMismatch, match="未完成"):
        await guard.check(runtime.sandbox, {"fetch"})
    with pytest.raises(WorkspaceMismatch, match="未完成"):
        await guard.check(runtime.sandbox, {"push"})
    git(checkout, "merge", "--abort")
    gitdir = Path(git(checkout, "rev-parse", "--absolute-git-dir").strip())
    (gitdir / "rebase-merge").mkdir()
    with pytest.raises(WorkspaceMismatch, match="未完成"):
        await guard.check(runtime.sandbox)


@requires_git
async def test_lease_does_not_authorize_overwriting_advanced_remote(linked):
    _, guard, checkout, runtime, _ = linked
    git(checkout, "push", "origin", guard.branch)
    await guard.check(runtime.sandbox, {"push"}, lease=True)
    origin = checkout.parents[2] / "origin"
    git(origin, "commit", "--allow-empty", "-qm", "advanced")
    git(origin, "branch", "-f", guard.branch, "HEAD")
    with pytest.raises(WorkspaceMismatch, match="禁止覆盖"):
        await guard.check(runtime.sandbox, {"push"}, lease=True)
    git(checkout, "fetch", "origin")
    with pytest.raises(WorkspaceMismatch, match="禁止覆盖"):
        await guard.check(runtime.sandbox, {"push"}, lease=True)


@requires_git
async def test_qa_reads_task_without_execution_or_sync(linked):
    from ai_coding_harness.db import dao
    from ai_coding_harness.server.pull_tracking import PullTracker

    turn, guard, checkout, runtime, _ = linked
    settings = Settings(_env_file=None)
    middleware = BoundaryMiddleware(policy_for("qa", settings), settings=settings)
    handler = AsyncMock()
    original = runtime.sandbox.run
    runtime.sandbox.run = AsyncMock(wraps=original)
    session = turn.base_workspace[0]
    db = turn.binding_service._database
    qa = _context(db)
    qa.base_workspace = session, runtime
    qa.runtime = runtime

    # The current PR can fast-forward. QA must still read the local version.
    origin = checkout.parents[2] / "origin"
    git(origin, "commit", "--allow-empty", "-qm", "remote only")
    git(origin, "branch", guard.branch)
    tip = git(origin, "rev-parse", "HEAD").strip()
    raw = {"number": 3, "state": "open", "base": {"ref": "main", "sha": guard.base},
           "head": {"ref": guard.branch, "sha": guard.base, "repo": {"full_name": "owner/repo"}}}
    client = SimpleNamespace(get_pull=AsyncMock(return_value=raw))
    tracker = PullTracker(None, db, session.repo, session.db_id, client)
    pull = await tracker.record(raw, source="agent", mark_synced=True)
    async with db.session() as sql:
        row = await dao.get_task_repository(sql, session=session, task_id=guard.task_id, session_repo_id=db.binding_id)
        row.pull_request_id = pull.id
    raw["head"]["sha"] = tip
    assert (await tracker.record(raw)).synced_head_sha == guard.base
    draft = checkout / "draft.py"
    head = git(checkout, "rev-parse", "HEAD").strip()
    assert head == guard.base != tip

    async def call(name, **args):
        request = ToolCallRequest(
            tool_call={"id": "read", "name": name, "args": args}, tool=None, state=None,
            runtime=SimpleNamespace(context=qa),
        )
        return await middleware.awrap_tool_call(request, handler)

    path = guard.directory
    status = await call("execute", command=f"git -C {path} status --short")
    assert status.status == "success" and head in status.text
    assert git(checkout, "rev-parse", "HEAD").strip() == head
    async with db.session() as sql:
        row = await dao.get_task_repository(sql, session=session, task_id=guard.task_id, session_repo_id=db.binding_id)
        assert row.pull.head_sha == tip and row.pull.synced_head_sha == head
    draft.write_text("only-in-task")
    for name, args, detail in [
        ("read_file", {"file_path": path + "/draft.py", "limit": 10}, "only-in-task"),
        ("ls", {"path": path}, "draft.py"),
        ("glob", {"path": path, "pattern": "**/*.py"}, "draft.py"),
        ("grep", {"path": path, "pattern": "only-in-task"}, "draft.py"),
        ("execute", {"command": f"git -C {path} diff --stat"}, "未提交修改"),
        ("execute", {"command": f"git -C {path} status --short"}, "?? draft.py"),
        ("execute", {"command": f"git -C {path} log --oneline -1"}, "base"),
        ("execute", {"command": f"cat {path}/draft.py"}, "only-in-task"),
    ]:
        result = await call(name, **args)
        assert result.status == "success" and detail in result.text, result.text
        assert head in result.text and "未跟踪" in result.text
    for name, args in [
        ("execute", {"command": f"git -C {path} fetch"}),
        ("execute", {"command": f"git -C {path} diff --output=bad"}),
        ("execute", {"command": f"cat {path}/draft.py > {path}/bad"}),
        ("execute", {"command": f"cat {path}/draft.py; touch bad"}),
        ("execute", {"command": f"cd {path} && python run.py"}),
        ("read_file", {"file_path": path + "/.git"}),
        ("read_file", {"file_path": path + "/../secret"}),
        ("read_file", {"file_path": path + "0/draft.py"}),
        ("write_file", {"file_path": path + "/bad", "content": "x"}),
    ]:
        assert (await call(name, **args)).status == "error"
    git(checkout, "switch", "-c", "unexpected")
    result = await call("read_file", file_path=path + "/draft.py")
    assert result.status == "error" and "unexpected" in result.text
    assert git(checkout, "branch", "--show-current").strip() == "unexpected"
    assert not qa.resources and not qa.opened_task and qa.task_id is None
    assert not (checkout / "bad").exists() and draft.read_text() == "only-in-task"
    handler.assert_not_called()
    for c in runtime.sandbox.run.await_args_list:
        assert all(token not in c.args[0] for token in (" fetch ", " ls-remote ", "git checkout", "git clone"))


@requires_git
async def test_compare_finished_checkouts_does_not_rebind_or_recreate(linked):
    from ai_coding_harness.db import dao
    from tests.test_qa_task_reads import create_task

    turn, guard, checkout, _, _ = linked
    db = turn.binding_service._database
    settings = Settings(_env_file=None)
    middleware = BoundaryMiddleware(policy_for("qa", settings), settings=settings)
    original = dict(turn.resources)
    handler = AsyncMock()
    repo = checkout.parents[2] / "repos" / f"repo-{guard.repository_id}"
    paths = {}
    for status in ("merged", "closed"):
        task_id = await create_task(db, status, base=guard.base)
        target = checkout.parents[1] / str(task_id) / str(guard.repository_id)
        branch = f"harness/task-{task_id}-repo-{guard.repository_id}"
        git(repo, "worktree", "add", "-qb", branch, target.as_posix(), guard.base)
        (target / "note").write_text(status)
        paths[task_id] = status

    async def inspect(task_id):
        path = f"/ai_coding/project/tasks/{task_id}/{guard.repository_id}/note"
        return await middleware.awrap_tool_call(ToolCallRequest(
            tool_call={"id": str(task_id), "name": "read_file", "args": {"file_path": path, "limit": 10}},
            tool=None, state=None, runtime=SimpleNamespace(context=turn),
        ), handler)

    for task_id, status in paths.items():
        result = await inspect(task_id)
        assert result.status == "success" and status in result.text, result.text
        async with db.session() as sql:
            task = await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)
            assert task.status == status and task.repositories[0].prepared

    missing = await create_task(db, "closed", base=guard.base)
    assert "目录缺失" in (await inspect(missing)).text
    assert not (checkout.parents[1] / str(missing)).exists()
    pending = await create_task(db, "active", prepared=False)
    assert "尚未准备" in (await inspect(pending)).text
    assert (await inspect(missing + 999)).status == "error"
    assert turn.task_id == guard.task_id and turn.resources == original
    handler.assert_not_called()
