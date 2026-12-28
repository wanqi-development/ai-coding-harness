"""Real source refs, with independent clones and linked task checkouts."""

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_coding_harness.server.pr_workspace import check_source
from ai_coding_harness.server.task_git import TaskGit
from tests.git_repo import GIT, git, requires_git


@pytest.fixture(params=[False, True], ids=["linked", "external"])
def source(tmp_path, request):
    shell = Path(GIT).resolve().parents[1] / "bin/sh.exe"
    shell = str(shell) if shell.exists() else shutil.which("sh")
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-qb", "main")
    git(remote, "commit", "--allow-empty", "-qm", "A")
    base = git(remote, "rev-parse", "HEAD").strip()
    branch = "topic" if request.param else "harness/task-1-repo-7"
    git(remote, "branch", branch)
    task = tmp_path / "tasks/1/7"
    repo = tmp_path / "repos/repo-7"
    if request.param:
        git(tmp_path, "clone", "-qb", branch, remote.as_uri(), task.as_posix())
    else:
        git(tmp_path, "clone", "-q", remote.as_uri(), repo.as_posix())
        git(repo, "worktree", "add", "-qb", branch, task.as_posix(), base)
    git(remote, "switch", "-q", branch)

    async def run(command, **kwargs):
        assert kwargs["allow_replay"] is False
        root = tmp_path.as_posix()
        if tmp_path.drive:
            root = "/" + root[0].lower() + root[2:]
        return await asyncio.to_thread(subprocess.run, [shell, "-s"], cwd=tmp_path, check=False, text=True,
                                       input=command.replace("/project/", root + "/"), capture_output=True)

    async def execute(*args, **kwargs):
        proc = await run(*args, **kwargs)
        return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    guard = TaskGit("/project/tasks/1/7", 1, 7, branch, remote.as_uri(), base, request.param)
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
