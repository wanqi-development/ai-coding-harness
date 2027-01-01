"""One task, real Git and PostgreSQL, with only the hosting platform simulated."""

import asyncio
import json
import os
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import SessionRecordDetail
from ai_coding_harness.server.git_receipts import reconcile_git
from ai_coding_harness.server.turn.records import TurnRecords
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools import git as platform
from ai_coding_harness.tools.review import ReviewContext, build_review_tools
from ai_coding_harness.tools.work_task import WorkTaskContext
from tests.git_repo import GIT, git, requires_git
from tests.test_reviews import _database
from tests.test_turn_finalizer import _finish, _setup
from tests.turn_context import tool_config


@requires_git
async def test_review_push_delivery_recheck_and_replay(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", str(origin))
    async with _database(tmp_path) as (db, sid):
        session, key = db.owner, db.binding_id
        rid = session.get_repository(key).repository_id
        repo = tmp_path / "repos" / f"repo-{rid}"
        git(tmp_path, "init", "-b", "main", str(repo))
        git(repo, "remote", "add", "origin", origin.as_posix())
        git(repo, "commit", "--allow-empty", "-m", "base")
        base = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "push", "origin", "main")
        async with db.session() as sql:
            task = await dao.create_work_task(
                sql, session=session, session_repo_id=key, title="review", requirement_summary="delivery",
                branch="topic", base_ref="main",
            )
            row, = task.repositories
            row.base_commit, row.prepared = base, True
        checkout = tmp_path / "tasks" / str(task.id) / str(rid)
        git(repo, "worktree", "add", "-b", "topic", str(checkout), base)
        directory = "/project/" + checkout.relative_to(tmp_path).as_posix()
        shell = Path(GIT).parents[1] / "bin/bash.exe" if os.name == "nt" else "bash"

        async def run(command, *, cwd=None, timeout):
            # Map sandbox paths and the mock hosting URL into this test's temporary directory.
            command = command.replace(session.repo.web_url + ".git", shlex.quote(origin.as_posix()))
            command = command.replace(session.repo.web_url, shlex.quote(origin.as_posix()))
            command = command.replace("/tmp/aih-pr-review-", "./aih-pr-review-")
            command = command.replace("/project/", shlex.quote(tmp_path.as_posix()) + "/")
            result = await asyncio.to_thread(
                subprocess.run, [shell, "-c", command], cwd=checkout if cwd else tmp_path, capture_output=True, encoding="utf8",
                timeout=timeout.total_seconds() if cwd else timeout, env={**os.environ, "GIT_ALLOW_PROTOCOL": "file"},
            )
            return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout, output=result.stdout)

        execution, graph, _, finalizer = _setup()
        turn = execution.context
        bound = TaskContext(sid, key, directory, task_id=task.id, branch="topic", base_ref="main")
        backend = SimpleNamespace(aexecute=run)
        turn.bind_workspace(session, Workspace(SimpleNamespace(run=run), backend, bound, {"base_commit": base}))
        (checkout / "file.txt").write_text("candidate", encoding="utf8")
        git(checkout, "add", "file.txt")
        git(checkout, "commit", "-m", "candidate")
        sha = git(checkout, "rev-parse", "HEAD").strip()
        await reconcile_git(db, turn)
        remote = {"number": 7, "state": "open", "html_url": "https://gitee.com/owner/repo/pulls/7",
                  "base": {"ref": "main", "sha": base}, "head": {"ref": "topic", "sha": sha}}
        client = SimpleNamespace(
            find_open_pull=AsyncMock(return_value=None), create_pr=AsyncMock(return_value=remote),
            get_pull=AsyncMock(return_value=remote), comment_pr=AsyncMock(return_value={"html_url": "ok"}),
        )
        monkeypatch.setattr(platform, "build_git_client", lambda *_: client)
        review = ReviewContext(db, sid, "gitee", "owner", "repo", directory, backend, pr_client=client)
        tools = {tool.name: tool for tool in [
            *build_review_tools(review),
            *platform.build_pr_tools(Settings(_env_file=None), session.repo, database=db, session_id=sid,
                                     work_task_ctx=WorkTaskContext(db, session)),
        ]}

        async def call(name, **args):
            return await tools[name].ainvoke({"session_repo_id": key, **args}, config=tool_config(turn))

        report = {"report_markdown": "review", "findings": []}
        span = await call("prepare_local_review")
        assert base in span and sha in span
        assert "已保存" in await call("save_review", base_sha=base, head_sha=sha, **report)
        pr = {"task_id": task.id, "title": "change", "body": "reviewed"}
        assert "PR_CREATE_BLOCKED" in await call("create_pr", **pr)
        client.create_pr.assert_not_awaited()
        git(checkout, "push", "origin", "topic")
        assert "PR 已创建" in await call("create_pr", **pr)
        assert "直接复用" in await call("create_pr", **pr)
        client.create_pr.assert_awaited_once()
        assert sha in await call("prepare_pr_review", number=7)
        assert "已保存" in await call("save_review", stage="pr", pull_request_number=7, **report)
        old_id = turn.pr.reports[rid, 7]
        git(repo, "checkout", "-b", "upstream", sha)
        git(repo, "commit", "--allow-empty", "-m", "remote update")
        git(repo, "push", "origin", "HEAD:refs/heads/topic")
        latest = git(repo, "rev-parse", "HEAD").strip()
        remote["head"] = {"ref": "topic", "sha": latest}
        blocked = json.loads(await call("comment_pr", number=7, review_id=old_id, body="old"))
        assert blocked["code"] == "REVIEW_VERSION_MISMATCH"
        assert blocked["details"]["reviewed_sha"] == sha and blocked["details"]["latest_sha"] == latest
        client.comment_pr.assert_not_awaited()
        # Simulate the user's separate authorization to review and publish the new version.
        assert latest in await call("prepare_pr_review", number=7)
        assert "已保存" in await call("save_review", stage="pr", pull_request_number=7, **report)
        new_id = turn.pr.reports[rid, 7]
        assert new_id != old_id
        assert "已发布" in await call("comment_pr", number=7, review_id=new_id, body="new")
        client.comment_pr.assert_awaited_once_with(number=7, body="new")
        finalizer._records = TurnRecords(database=db)
        frames = await _finish(finalizer, execution, graph, "PR #7")
        assert [frame["type"] for frame in frames] == ["ai", "usage"]
        async with db.session() as sql:
            saved = await sql.get(SessionRecordDetail, frames[-1]["record_id"])
            assert saved.content == "PR #7" and "changes" not in saved.extra
            assert [entry["pr_number"] for entry in saved.extra["deliveries"]] == [7]
            old, _ = await dao.get_review(sql, session_id=sid, review_id=old_id)
            new, _ = await dao.get_review(sql, session_id=sid, review_id=new_id)
            assert (old.head_sha, new.head_sha) == (sha, latest)
