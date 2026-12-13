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
                                capture_output=True)
        assert result.returncode == 0, result.stderr

    ensure(first)
    left = tmp_path / "plans" / "plan-1" / "repo-1" / "sample.txt"
    left.write_text("draft from plan 1", encoding="utf-8")
    ensure(second)
    ensure(first)
    right = tmp_path / "plans" / "plan-2" / "repo-1" / "sample.txt"
    assert right.read_text(encoding="utf-8") == "baseline"
    assert tracked.read_text(encoding="utf-8") == "baseline"
    assert left.read_text(encoding="utf-8") == "draft from plan 1"
