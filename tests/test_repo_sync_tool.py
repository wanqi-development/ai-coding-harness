"""Exercise the actual sandbox program against local Git remotes and linked worktrees."""

import asyncio
import shlex
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.tools.repo_sync import sync_base


def git(directory, *args):
    return subprocess.check_output([
        "git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
        *args,
    ], cwd=directory, text=True).strip()


def commit(remote, content):
    (remote / "README.md").write_text(content)
    git(remote, "add", ".")
    git(remote, "commit", "-qm", content)
    return git(remote, "rev-parse", "HEAD")


class Sandbox:
    offline = False

    async def run(self, command, *, timeout, allow_replay):
        assert not allow_replay
        shell = shutil.which("sh") or str(Path(shutil.which("git")).resolve().parents[1] / "bin/sh.exe")
        command = command.replace("python3 -I", shlex.quote(Path(sys.executable).as_posix()) + " -I")
        if self.offline:
            command = command.replace("branch, sha = target(configured)", "raise ConnectionError")
        proc = await asyncio.to_thread(
            subprocess.run, [shell, "-s"], input=command, capture_output=True, text=True, timeout=30, check=False,
        )
        return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout)


@pytest.fixture
def repo(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-q", "-b", "main")
    (remote / ".gitignore").write_text("*.cache\n")
    commit(remote, "main")
    git(remote, "checkout", "-qb", "develop")
    commit(remote, "A")
    git(remote, "checkout", "-q", "main")
    root = tmp_path / "base"
    sandbox = Sandbox()

    async def sync(branch="develop", notify=None):
        return await sync_base(sandbox, PurePosixPath(root.as_posix()), remote.as_uri(), branch,
                               require_existing=False, notify=notify)

    return root, remote, sandbox, sync


async def test_align_and_recheck(repo):
    root, remote, sandbox, sync = repo
    first = await sync()
    assert (root / "README.md").read_text() == "A"
    assert git(root, "branch", "--show-current") == ""
    git(remote, "checkout", "-q", "develop")
    sha = commit(remote, "C")
    await first.check(sandbox, root.as_posix(), remote.as_uri())
    assert (root / "README.md").read_text() == "A"
    second = await sync()
    assert second.sha == sha and (root / "README.md").read_text() == "C"
    with pytest.raises(ValueError):
        await first.check(sandbox, root.as_posix(), remote.as_uri())
    git(remote, "checkout", "-q", "main")
    assert (await sync("")).branch == "main"
    assert (root / "README.md").read_text() == "main"
    with pytest.raises(ValueError):
        await sync("missing")


async def test_notice_before_selective_rebuild(repo):
    root, _, _, sync = repo
    first = await sync()
    tasks = []
    for i in range(2):
        task = root.parent / f"task{i}"
        git(root, "worktree", "add", "-qb", f"task-{i}", task.as_posix())
        sha = commit(task, f"task-{i}")
        (task / "local").write_text("pending")
        tasks.append((task, sha))
    (root / "README.md").write_text("private")
    (root / "test_x.py").write_text("private")
    git(root, "add", ".")
    (root / "new file").write_text("private")
    (root / "keep.cache").write_text("ignored")

    async def notify(message):
        assert (root / "README.md").read_text() == "private"
        assert all(item in message for item in (
            "README.md", "测试", "已暂存", "未跟踪", "new file", "用途无法确定", "编码任务", "origin/develop", first.sha,
        ))
        assert "private" not in message
        return True

    current = await sync(notify=notify)
    assert current.revision != first.revision
    assert (root / "README.md").read_text() == "A"
    assert not (root / "new file").exists() and not (root / "test_x.py").exists()
    assert (root / "keep.cache").read_text() == "ignored"
    for task, sha in tasks:
        assert git(task, "rev-parse", "HEAD") == sha
        assert (task / "local").read_text() == "pending"


@pytest.mark.parametrize("cause", ["no_ack", "remote", "local", "nested", "commit", "bad_target"])
async def test_refuse_unsafe_rebuild(repo, cause):
    root, remote, _, sync = repo
    await sync()
    if cause == "nested":
        git(root, "init", "-q", "nested")
    if cause == "commit":
        commit(root, "unique")
    (root / "README.md").write_text("changed")
    local = root / "local"
    local.write_text("old")

    async def notify(message):
        if cause == "local":
            local.write_text("new")
        if cause == "remote":
            git(remote, "checkout", "-q", "develop")
            commit(remote, "moved")
        return cause != "no_ack"

    with pytest.raises(ValueError):
        await sync("missing" if cause == "bad_target" else "develop", notify)
    assert (root / "README.md").read_text() == "changed"
    assert local.read_text() == ("new" if cause == "local" else "old")


async def test_offline_requires_trusted_clean_version_and_notice(repo):
    root, _, sandbox, sync = repo
    version = await sync()
    sandbox.offline = True
    notify = AsyncMock(return_value=True)
    assert (await sync(notify=notify)).offline
    assert version.sha in notify.await_args.args[0]
    with pytest.raises(ValueError):
        await sync()
    with pytest.raises(ValueError):
        await sync("main", notify)
    (root / "dirty").write_text("keep")
    with pytest.raises(ValueError):
        await sync(notify=notify)
    assert (root / "dirty").read_text() == "keep"
