"""Real Git and PostgreSQL, with an isolated local origin."""

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.db import dao
from ai_coding_harness.safety.git_policy import git_actions
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.git_receipts import reconcile_git
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from tests.git_repo import GIT, git, requires_git
from tests.test_work_tasks import _database
from tests.turn_context import turn_context


def test_git_actions():
    assert git_actions("git add . && git commit -m test && git push origin topic") == {"add", "commit", "push"}
    assert git_actions('bash -c "git -C . commit -m msg"') == {"commit"}
    assert git_actions('git log --grep "git commit"') == {"log"}


@requires_git
async def test_receipts_from_real_checkout(tmp_path, monkeypatch):
    remote = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", str(remote))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-b", "topic")
    git(checkout, "remote", "add", "origin", remote.as_posix())
    git(checkout, "commit", "--allow-empty", "-m", "base")
    base = git(checkout, "rev-parse", "HEAD").strip()
    shell = Path(GIT).parents[1] / "bin/bash.exe" if os.name == "nt" else "bash"

    async def run(command, *, cwd=None, timeout):
        assert cwd in {None, task.repo_dir}
        command = command.replace(task.repo_dir, ".")
        proc = await asyncio.to_thread(
            subprocess.run, [shell, "-c", command], cwd=checkout, capture_output=True, encoding="utf8", check=False,
        )
        return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout)

    async with _database(tmp_path) as (database, sid):
        session = database.owner
        key = database.binding_id
        monkeypatch.setattr(type(session), "repo", property(lambda _: SimpleNamespace(web_url=remote.as_posix())))
        async with database.session() as db:
            parent = await dao.create_work_task(
                db, session=session, session_repo_id=key, title="docs", requirement_summary="original",
                branch="topic", base_ref="main",
            )
            row, = parent.repositories
            row.base_commit, row.prepared = base, True
            task_id = parent.id
        path = f"/project/tasks/{task_id}/{session.get_repository(key).repository_id}"
        task = TaskContext(sid, key, path, task_id=task_id, branch="topic", base_ref="main", operation="execute", pr_number=1)
        turn = turn_context(session=session)
        turn.bind_workspace(session, Workspace(SimpleNamespace(run=run), None, task, {"base_commit": base}))
        middleware = BoundaryMiddleware(policy_for("coder"), database=database)
        request = ToolCallRequest(
            tool_call={"id": "one", "name": "execute", "args": {"command": "git commit -m docs"}},
            tool=None, state=None, runtime=SimpleNamespace(context=turn),
        )
        commits = []

        async def handler(_):
            for name in ("文档 1", "second"):
                (checkout / name).write_text(name, encoding="utf8")
                git(checkout, "add", "--", name)
                git(checkout, "commit", "-m", name)
                commits.append(git(checkout, "rev-parse", "HEAD").strip())
            return ToolMessage(content="ok", tool_call_id="one")

        with monkeypatch.context() as patch:
            patch.setattr(dao, "append_task_submission", AsyncMock(side_effect=RuntimeError("offline")))
            result = await middleware.awrap_tool_call(request, handler)
            assert "待补记" in result.text, result.text
        first, second = commits
        # Simulate the newest receipt arriving first. A missing older one must not become latest.
        async with database.session() as db:
            await dao.append_task_submission(
                db, session=session, task_id=task_id, session_repo_id=key, commit_sha=second,
                head_sha="", branch="topic", base_ref="main", summary="second",
            )
        payload = await reconcile_git(database, turn)
        assert payload["latest_commit_sha"] == second and not payload["latest_head_sha"]
        assert payload["current_summary"] == "original"
        assert payload["submissions"][-1]["changed_files"] == ["文档 1"]
        assert payload["submissions"][-1]["verification"] == []
        with pytest.raises(ValueError, match=second):
            await reconcile_git(database, turn, remote=True, expected_commit=first)
        git(checkout, "push", "origin", f"{first}:refs/heads/topic")
        payload = await reconcile_git(database, turn, remote=True)
        assert payload["latest_commit_sha"] == second and payload["latest_head_sha"] == first
        assert payload["submissions"][-1]["head_sha"] == first
        git(checkout, "push", "origin", "topic")
        # A lost push receipt is repaired before another local write.
        assert (await reconcile_git(database, turn))["latest_head_sha"] == second
        for _ in range(2):
            payload = await reconcile_git(database, turn, remote=True)
            assert payload["latest_commit_sha"] == payload["latest_head_sha"] == second
            assert len(payload["submissions"]) == 2
        assert turn.workspace.details["latest_head_sha"] == second
        async def commit_and_push(_):
            git(checkout, "commit", "--allow-empty", "-m", "third")
            git(checkout, "push", "origin", "topic")
            return ToolMessage(content="pushed", tool_call_id="two")

        combined = ToolCallRequest(
            tool_call={"id": "two", "name": "execute", "args": {
                "command": "git commit --allow-empty -m third && git push origin topic",
            }},
            tool=None, state=None, runtime=SimpleNamespace(context=turn),
        )
        result = await middleware.awrap_tool_call(combined, commit_and_push)
        third = git(checkout, "rev-parse", "HEAD").strip()
        assert third != second and third in result.text, result.text
        assert turn.workspace.details["latest_commit_sha"] == turn.workspace.details["latest_head_sha"] == third
        assert len(turn.workspace.details["submissions"]) == 3
        # Simulate a verified fast-forward followed by a local Coding commit.
        git(checkout, "commit", "--allow-empty", "-m", "upstream")
        upstream = git(checkout, "rev-parse", "HEAD").strip()
        async with database.session() as db:
            pull = await dao.upsert_pull_request(
                db, platform="gitee", owner="owner", repo="repo", number=1, state="open",
                source="external", head_ref="topic", head_sha=upstream, synced_head_sha=upstream,
            )
            row = await dao.get_task_repository(db, session=session, task_id=task_id, session_repo_id=key)
            row.pull_request_id = pull.id
        payload = await reconcile_git(database, turn)
        assert payload["base_commit"] == base and payload["latest_commit_sha"] == third
        git(checkout, "commit", "--allow-empty", "-m", "local fix")
        local = git(checkout, "rev-parse", "HEAD").strip()
        payload = await reconcile_git(database, turn)
        assert payload["latest_commit_sha"] == local
        assert {s["commit_sha"] for s in payload["submissions"]} == {first, second, third, local}
        git(checkout, "switch", "-c", "other")
        with pytest.raises(ValueError):
            await reconcile_git(database, turn)
