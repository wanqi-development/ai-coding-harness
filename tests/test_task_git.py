"""A cached binding must not authorize work in a switched checkout."""

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolMessage

from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.config import Settings
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.task_git import TaskGit, WorkspaceMismatch
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import WorkspaceManager
from tests.git_repo import GIT, git, requires_git
from tests.test_work_tasks import _context, _database, _invoke


@pytest.fixture
async def linked(tmp_path):
    git_shell = Path(GIT).resolve().parent.parent / "bin" / "sh.exe"
    shell = str(git_shell) if git_shell.is_file() else shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell unavailable")
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "commit", "--allow-empty", "-qm", "base")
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
    git(checkout, "merge", "other", check=False)
    assert git(checkout, "ls-files", "-u")
    await guard.check(runtime.sandbox, {"add"})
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
