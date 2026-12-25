"""PR head → 沙箱工作区的安全同步。"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_coding_harness.server.pr_workspace import (
    pull_head,
    pull_refs,
    sync_command,
    sync_pull_workspace,
)
from tests.git_repo import GIT, git, make_origin, requires_git


def _pull(number: int, *, ref: str = "feature/x", sha: str = "a" * 40) -> dict:
    return {"number": number, "head": {"ref": ref, "sha": sha}, "state": "open"}


def test_sync_command_quotes_user_controlled_branch_names() -> None:
    command = sync_command(
        repo_url="https://gitee.com/acme/demo.git",
        repo_dir="/ai_coding/project/demo",
        head_ref="feature/x; touch /tmp/pwned",
        head_sha="a" * 40,
    )

    assert "head_ref='feature/x; touch /tmp/pwned'" in command
    assert "git fetch origin \"$head_ref\"" in command


def test_pull_head_tolerates_missing_payload() -> None:
    assert pull_head({"head": None}) == ("", "")
    assert pull_head(_pull(1)) == ("feature/x", "a" * 40)


def test_pull_refs_prefers_branches_and_falls_back_to_shas() -> None:
    pull = {
        "base": {"ref": "main", "sha": "b" * 40},
        "head": {"ref": "feature/x", "sha": "a" * 40},
    }

    assert pull_refs(pull) == {"base": "main", "head": "feature/x"}
    assert pull_refs(
        {"base": {"sha": "b" * 40}, "head": {"sha": "a" * 40}}
    ) == {"base": "b" * 40, "head": "a" * 40}
    assert pull_refs({"base": None, "head": {"ref": "x"}}) is None


async def test_sync_reports_dirty_worktree_without_binding_task() -> None:
    class _Sandbox:
        async def run(self, command, *, timeout):
            assert "git checkout -B" in command
            return SimpleNamespace(
                exit_code=42,
                stdout="__HARNESS_WORKTREE_DIRTY__\n",
                stderr="",
            )

    result = await sync_pull_workspace(
        SimpleNamespace(sandbox=_Sandbox()),
        repo_url="https://gitee.com/acme/demo.git",
        repo_dir="/ai_coding/project/demo",
        pull=_pull(24),
    )

    assert result.ok is False
    assert "未提交的本地修改" in result.message


async def test_sync_returns_the_synced_pull() -> None:
    class _Sandbox:
        async def run(self, command, *, timeout):
            return SimpleNamespace(
                exit_code=0,
                stdout=f"__HARNESS_SYNCED__ {'a' * 40}\n",
                stderr="",
            )

    pull = _pull(24)
    result = await sync_pull_workspace(
        SimpleNamespace(sandbox=_Sandbox()),
        repo_url="https://gitee.com/acme/demo.git",
        repo_dir="/ai_coding/project/demo",
        pull=pull,
    )

    assert result.ok is True
    assert result.pull is pull
    assert result.local_head_sha == pull["head"]["sha"]


async def test_sync_preserves_dirty_work_when_head_already_matches() -> None:
    class _Sandbox:
        async def run(self, command, *, timeout):
            assert "git fetch origin" in command
            return SimpleNamespace(
                exit_code=0,
                stdout=f"__HARNESS_WORKTREE_PRESERVED__\n__HARNESS_SYNCED__ {'a' * 40}\n",
                stderr="",
            )

    pull = _pull(24)
    result = await sync_pull_workspace(
        SimpleNamespace(sandbox=_Sandbox()),
        repo_url="https://gitee.com/acme/demo.git",
        repo_dir="/ai_coding/project/demo",
        pull=pull,
    )

    assert result.ok is True
    assert result.preserved is True
    assert result.local_head_sha == pull["head"]["sha"]
    assert "保留" in result.message


@requires_git
@pytest.mark.parametrize("relation", ["ahead", "behind", "diverged", "dirty_ahead"])
async def test_sync_workspace_branch_relationships(tmp_path: Path, relation: str) -> None:
    assert GIT is not None
    git_sh = Path(GIT).resolve().parent.parent / "bin" / "sh.exe"
    shell = shutil.which("sh") or (str(git_sh) if git_sh.is_file() else None)
    if shell is None:
        pytest.skip("POSIX shell is unavailable")

    origin = make_origin(tmp_path)
    workspace = tmp_path / "workspace"
    git(tmp_path, "clone", "--quiet", "--branch", "feature/x", str(origin), str(workspace))
    git(origin, "checkout", "--quiet", "feature/x")
    if relation in {"ahead", "diverged", "dirty_ahead"}:
        git(workspace, "commit", "--allow-empty", "-qm", "local only")
    if relation in {"behind", "diverged"}:
        git(origin, "commit", "--allow-empty", "-qm", "remote only")
    if relation == "dirty_ahead":
        (workspace / "local.txt").write_text("uncommitted", encoding="utf-8")
    local_before = git(workspace, "rev-parse", "HEAD").strip()
    remote_head = git(origin, "rev-parse", "HEAD").strip()

    class _Sandbox:
        async def run(self, command, *, timeout):
            proc = await asyncio.to_thread(
                subprocess.run, [shell, "-c", command], cwd=tmp_path, check=False,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout.total_seconds(),
            )
            return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    result = await sync_pull_workspace(
        SimpleNamespace(sandbox=_Sandbox()), repo_url=origin.as_posix(),
        repo_dir=workspace.as_posix(), pull=_pull(39, sha=remote_head),
    )
    expected_head = remote_head if relation == "behind" else local_before
    assert git(workspace, "rev-parse", "HEAD").strip() == expected_head
    assert git(origin, "rev-parse", "HEAD").strip() == remote_head
    if relation in {"ahead", "behind", "dirty_ahead"}:
        assert result.ok, result.message
        assert result.local_head_sha == expected_head
        if relation == "dirty_ahead":
            assert result.preserved
            assert (workspace / "local.txt").read_text(encoding="utf-8") == "uncommitted"
    else:
        assert not result.ok
        assert ("分叉" if relation == "diverged" else "未提交") in result.message
