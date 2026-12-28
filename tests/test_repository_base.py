"""The PR base and the memory snapshot must follow the same repository setting."""

import shutil
import subprocess
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.db.dao.session_repositories import RepositoryBinding
from ai_coding_harness.server.plan_worktree import repository_base, repository_checkout_command
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.user_runtime import UserRuntimeSettings
from ai_coding_harness.session.workspace import WorkspaceManager


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "branch"), [("github", "dev"), ("gitee", "release/1")])
async def test_scoped_base_for_new_tasks(platform, branch):
    manager = WorkspaceManager(
        settings=Settings(_env_file=None, github_base_branch="global"),
        database=None, store=None, safety=None,
    )
    manager._requires_original_repository = AsyncMock(return_value=False)
    binding = RepositoryBinding(5, 6, f"https://{platform}.com/team/demo", platform, "team", "demo")
    session = Session("session", 1, user_id=7, repositories={5: binding}).for_repository(5)
    session.runtime_settings = UserRuntimeSettings(
        user_id=7, repo_view_dir="", repo_view_dir_source="default",
        github_base_branch=" dev ", gitee_base_branch="release/1",
        github_access_token="", github_username="", gitee_access_token="", gitee_username="",
        agent_models={},
    )
    sha = "a" * 40
    result = SimpleNamespace(exit_code=0, stdout=f"{branch}\n{sha}")
    runtime = SimpleNamespace(sandbox=SimpleNamespace(run=AsyncMock(return_value=result)))
    assert await manager.resolve_repository_base(session, runtime) == (branch, sha)
    assert f"base={branch}\n" in runtime.sandbox.run.await_args.args[0]
    result.stdout = f"other\n{sha}"
    with pytest.raises(ValueError, match="与请求不符"):
        await manager.resolve_repository_base(session, runtime)
    session.user_id = 8
    with pytest.raises(ValueError, match="当前用户"):
        await manager.resolve_repository_base(session, runtime)


def test_live_remote_head_overrides_stale_clone_without_switching_branch(tmp_path):
    git = shutil.which("git")
    if not git:
        pytest.skip("git unavailable")
    git_sh = Path(git).resolve().parent.parent / "bin" / "sh.exe"
    shell = shutil.which("sh") or (str(git_sh) if git_sh.is_file() else None)
    if not shell:
        pytest.skip("POSIX shell unavailable")

    def run(*args):
        return subprocess.check_output([git, *args], cwd=tmp_path, text=True).strip()

    run("init", "-q", "-b", "main", "remote")
    run("-C", "remote", "-c", "user.name=Tester", "-c", "user.email=test@example.org",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "initial")
    sha = run("-C", "remote", "rev-parse", "HEAD")
    run("-C", "remote", "branch", "dev")
    remote = (tmp_path / "remote").as_uri()

    def fetch(branch=""):
        command = repository_checkout_command(PurePosixPath("clone"), remote, primary_branch=branch)
        return subprocess.run([shell, "-s"], input=command, text=True, capture_output=True,
                              cwd=tmp_path, check=False)

    required = repository_checkout_command(PurePosixPath("clone"), remote, require_existing=True)
    assert "clone --" not in required
    missing = subprocess.run([shell, "-s"], input=required, text=True, capture_output=True,
                             cwd=tmp_path, check=False)
    assert missing.returncode != 0 and not (tmp_path / "clone").exists()
    initial = fetch()
    assert initial.returncode == 0, initial.stderr
    assert repository_base(initial.stdout, "") == ("main", sha)
    run("-C", "clone", "fetch", "origin", "main")
    run("-C", "remote", "switch", "dev")
    run("-C", "remote", "-c", "user.name=Tester", "-c", "user.email=test@example.org",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "dev")
    dev = run("-C", "remote", "rev-parse", "HEAD")
    assert repository_base(fetch("dev").stdout, "dev") == ("dev", dev)
    assert run("-C", "clone", "rev-parse", "FETCH_HEAD") == sha
    assert repository_base(fetch().stdout, "") == ("dev", dev)
    assert run("-C", "clone", "branch", "--show-current") == "main"
    assert fetch("missing").returncode != 0
    assert fetch("bad:ref").returncode != 0
