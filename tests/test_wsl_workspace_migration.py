from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from tests.git_repo import git, requires_git

pytestmark = requires_git

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "wsl" / "migrate-workspaces.py"


@pytest.fixture
def migration(tmp_path: Path):
    database = tmp_path / "harness.sqlite3"
    legacy = tmp_path / "legacy"
    native = tmp_path / "native"
    workspace = uuid4()
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE sessions (public_id TEXT, workspace_id TEXT, status TEXT)")
        db.executemany("INSERT INTO sessions VALUES (?, ?, ?)", [
            (workspace.hex, None, "active"),
            (uuid4().hex, workspace.hex, "archived"),
        ])
    repo = legacy / str(workspace) / "project"
    repo.mkdir(parents=True)
    git(repo, "init", "-b", "feature/test")
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    git(repo, "add", "--", "tracked.txt")
    git(repo, "commit", "-m", "Initial")
    (repo / "tracked.txt").write_text("staged\n", encoding="utf-8")
    git(repo, "add", "--", "tracked.txt")
    (repo / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("local change\n", encoding="utf-8")

    def run(*flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--db", str(database), "--source", str(legacy),
             "--destination", str(native), *flags],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )

    return run, repo, native / str(workspace) / "project"


def test_copy_preserves_git_state_and_source_and_allows_repeated_launch(migration):
    run, source, target = migration
    preview = run()
    assert preview.returncode == 0
    assert preview.stdout.count("待迁移") == 1
    assert not target.exists()
    assert run("--check").returncode == 1

    result = run("--apply")
    assert result.returncode == 0, result.stderr
    assert run("--check").returncode == 0
    for args in (
        ("rev-parse", "HEAD"), ("symbolic-ref", "HEAD"),
        ("status", "--porcelain"), ("diff", "--cached"), ("diff",),
    ):
        assert git(target, *args) == git(source, *args)
    assert (target / "untracked.txt").read_text() == "local change\n"
    (target / "tracked.txt").write_text("changed after migration\n", encoding="utf-8")
    assert run("--apply").returncode == 0
    assert (target / "tracked.txt").read_text() == "changed after migration\n"
    assert (source / "tracked.txt").read_text() == "unstaged\n"


def test_occupied_destination_is_never_overwritten(migration):
    run, source, target = migration
    target.mkdir(parents=True)
    (target / "untracked.txt").write_text("keep destination", encoding="utf-8")
    assert run("--apply").returncode == 1
    assert run("--check").returncode == 1
    assert (target / "untracked.txt").read_text() == "keep destination"
    assert (source / "untracked.txt").read_text() == "local change\n"
