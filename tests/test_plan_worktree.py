"""Verify isolated checkouts without cloning or contacting a remote."""

import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from ai_coding_harness.server.plan_worktree import PlanWorktree


def test_worktrees_preserve_each_plans_uncommitted_changes(tmp_path):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git not available")
    git_shell = Path(git).resolve().parent.parent / "bin" / "sh.exe"
    shell = shutil.which("sh") or (str(git_shell) if git_shell.is_file() else None)
    if shell is None:
        pytest.skip("POSIX shell not available")

    root = PurePosixPath(tmp_path.as_posix() if not tmp_path.drive else (
        "/" + tmp_path.drive[0].lower() + tmp_path.as_posix()[2:]
    ))
    first, second = PlanWorktree(root, 1, 1), PlanWorktree(root, 2, 1)
    repo = tmp_path / "repos" / "repo-1"
    repo.mkdir(parents=True)
    subprocess.run([git, "init", "-q", str(repo)], check=True)
    tracked = repo / "sample.txt"
    tracked.write_text("baseline", encoding="utf-8")
    subprocess.run([git, "-C", str(repo), "add", "sample.txt"], check=True)
    subprocess.run([
        git, "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "baseline",
    ], check=True)
    sha = subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    def ensure(worktree):
        result = subprocess.run([shell, "-s"], input=worktree.ensure_command(sha), text=True,
                                capture_output=True, check=False)
        assert result.returncode == 0, result.stderr

    subprocess.run([shell, "-s"], input=first.unclaimed_command(), text=True, check=True)
    ensure(first)
    left = tmp_path / "tasks" / "1" / "1" / "sample.txt"
    left.write_text("draft from plan 1", encoding="utf-8")
    subprocess.run([git, "-C", str(left.parent), "add", "sample.txt"], check=True)
    left.write_text("newer draft", encoding="utf-8")
    untracked = left.parent / "draft.txt"
    untracked.write_text("not committed", encoding="utf-8")
    ensure(second)
    ensure(first)
    right = tmp_path / "tasks" / "2" / "1" / "sample.txt"
    assert right.read_text(encoding="utf-8") == "baseline"
    assert tracked.read_text(encoding="utf-8") == "baseline"
    assert left.read_text(encoding="utf-8") == "newer draft"
    assert untracked.read_text(encoding="utf-8") == "not committed"
    assert subprocess.check_output([git, "-C", str(left.parent), "show", ":sample.txt"]) == b"draft from plan 1"
    left.parent.rename(tmp_path / "saved")
    result = subprocess.run([shell, "-s"], input=first.ensure_command(sha, require_existing=True),
                            text=True, capture_output=True, check=False)
    assert result.returncode != 0 and not left.parent.exists()
    assert "worktree add" not in first.ensure_command(sha, require_existing=True)


@pytest.mark.asyncio
async def test_plan_paths_survive_rebinding_but_task_uses_current_binding(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from ai_coding_harness.config import Settings
    from ai_coding_harness.db.dao.session_repositories import RepositoryBinding
    from ai_coding_harness.session.context import Session
    from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
    from ai_coding_harness.session.workspace import WorkspaceManager, default_repo_dir

    settings = Settings(_env_file=None)
    manager = WorkspaceManager(settings=settings, database=MagicMock(), store=None, safety=None)
    sha = "a" * 40
    pinned = SimpleNamespace(base_ref="main", base_commit=sha)
    sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(
        exit_code=0, stdout=f"main\n{sha}",
    )))
    runtime = SandboxRuntime(sandbox=sandbox, backend=object())
    monkeypatch.setattr("ai_coding_harness.session.workspace.build_composite_backend", lambda *args: object())
    for sid, binding_id in [(101, 11), (102, 25)]:
        binding = RepositoryBinding(binding_id, 6, "https://github.com/team/api", "github", "team", "api")
        session = Session(str(sid), sid, repositories={binding_id: binding})
        monkeypatch.setattr(manager, "_plan_checkout", AsyncMock(return_value=(binding, pinned)))
        row = SimpleNamespace(session_repo_id=binding_id, task=SimpleNamespace(plan_id=81, status="active"), task_id=57, id=57, prepared=True, workspace_version=1,
                              base_ref="main", base_commit=sha, branch="harness/task-57-repo-6", status="active")
        for name in ("get_task_by_plan", "get_task_repository"):
            monkeypatch.setattr("ai_coding_harness.db.dao." + name, AsyncMock(return_value=row))
        scoped, workspace = await manager.prepare_plan(session, runtime, 81)
        assert default_repo_dir(settings, scoped).endswith("/repos/repo-6")
        assert workspace.task.repo_dir.endswith("/tasks/57/6")
        assert workspace.task.branch == "harness/task-57-repo-6"
        assert workspace.task.session_repo_id == binding_id


@pytest.mark.parametrize("state", ["branch", "wrong-tip", "occupied", "stale", "wrong-root", "wrong-repo", "stale-path"])
def test_interrupted_checkout_preserves_git_state(tmp_path, state):
    from tests.git_repo import GIT, git

    if not GIT:
        pytest.skip("git unavailable")
    git_sh = Path(GIT).resolve().parent.parent / "bin" / "sh.exe"
    shell = str(git_sh) if git_sh.is_file() else shutil.which("sh")
    if not shell:
        pytest.skip("POSIX shell unavailable")
    root = PurePosixPath(tmp_path.as_posix() if not tmp_path.drive else (
        "/" + tmp_path.drive[0].lower() + tmp_path.as_posix()[2:]
    ))
    target = PlanWorktree(root, 11, 9)
    repo = tmp_path / "repos" / "repo-9"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "--allow-empty", "-qm", "A")
    base = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "branch", target.branch)
    git(repo, "commit", "--allow-empty", "-qm", "B")
    checkout = tmp_path / "tasks" / "11" / "9"
    other = tmp_path / "registered elsewhere"
    if state == "wrong-tip":
        git(repo, "branch", "-f", target.branch, "HEAD")
    if state in {"occupied", "stale", "wrong-root"}:
        git(repo, "worktree", "add", str(other), target.branch)
        if state == "stale":
            other.rename(tmp_path / "saved")
        if state == "wrong-root":
            checkout.mkdir(parents=True)
            shutil.copyfile(other / ".git", checkout / ".git")
    if state == "stale-path":
        git(repo, "worktree", "add", "--detach", str(checkout), base)
        checkout.rename(tmp_path / "saved")
    if state == "wrong-repo":
        git(tmp_path, "clone", str(repo), str(checkout))
        git(checkout, "switch", "-c", target.branch, base)
    before = git(repo, "worktree", "list", "--porcelain")
    tip = git(repo, "rev-parse", target.branch)

    def run(command):
        return subprocess.run([shell, "-s"], input=command, text=True, capture_output=True, check=False)

    assert run(target.unclaimed_command()).returncode != 0
    result = run(target.ensure_command(base))
    if state == "branch":
        assert result.returncode == 0, result.stderr
        assert git(checkout, "rev-parse", "HEAD").strip() == base
        assert run(target.ensure_command(base, require_existing=True)).returncode == 0
    else:
        assert result.returncode != 0
        assert git(repo, "worktree", "list", "--porcelain") == before
        assert checkout.exists() == (state in {"wrong-root", "wrong-repo"})
    assert git(repo, "rev-parse", target.branch) == tip
    assert git(repo, "branch", "--show-current").strip() == "main"
