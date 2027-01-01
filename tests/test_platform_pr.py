"""Platform API calls must not depend on a physical checkout."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolMessage
from sqlalchemy import select

from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.middleware.work_task_binding import WorkTaskBindingMiddleware
from ai_coding_harness.agent.pr_state import PrReviewTarget, PrState
from ai_coding_harness.config import Settings
from ai_coding_harness.core.tool_errors import BindingError
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import Review, User, WorkTask
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.server.pull_tracking import resolve_pull_repository
from ai_coding_harness.tools.git import build_pr_tools
from ai_coding_harness.tools.register import build_main_tools
from tests.test_reviews import _store
from tests.test_work_tasks import _context, _database
from tests.turn_context import tool_config


async def add_repo(db, platform, name="repo"):
    async with db.session() as sql:
        await add_binding(sql, session_id=db.owner.db_id, platform=platform, owner="owner",
                          name=name, url=f"https://{platform}.com/owner/{name}")
        db.owner.set_repositories(await list_bindings(sql, db.owner.db_id))
    return next(b.id for b in db.owner.repositories.values() if b.platform == platform and b.name == name)


async def test_platform_binding_is_local_to_the_call(tmp_path):
    async with _database(tmp_path) as (db, _):
        a = db.binding_id
        b = await add_repo(db, "github")
        session = db.owner.for_repository(a)
        for source in (None, "OWNER/repo", "owner/repo/pull/7"):
            with pytest.raises(BindingError) as err:
                await resolve_pull_repository(db, session, None, source)
            assert err.value.code == "REPOSITORY_REQUIRED"
        url = "https://github.com/Owner/Repo/pull/7"
        scoped, number = await resolve_pull_repository(db, session, None, url)
        assert scoped.target_binding.id == b and number == 7
        assert session.target_binding.id == a
        scoped, number = await resolve_pull_repository(db, session, a, "owner/repo.git")
        assert scoped.target_binding.id == a and number is None
        for key, source in ((a, url), (b, "owner/other"), (999, None), (a, "owner/repo/pulls/0")):
            with pytest.raises(BindingError):
                await resolve_pull_repository(db, session, key, source)
        for invalid in (replace(session, user_id=999), replace(session, db_id=999)):
            with pytest.raises(BindingError):
                await resolve_pull_repository(db, invalid, a)


async def test_platform_calls_through_middleware_never_prepare_code(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        a = db.binding_id
        b = await add_repo(db, "github")
        settings = Settings(_env_file=None)
        turn = _context(db)
        blocked = AsyncMock(side_effect=AssertionError("physical checkout requested"))
        turn.binding_service.prepare = blocked
        turn.runtime.sandbox = SimpleNamespace(run=blocked)
        turn.runtime.backend = SimpleNamespace(aexecute=blocked)
        events = []
        state = "open"

        async def pull(**kwargs):
            events.append("read")
            return {"number": kwargs["number"], "title": "GitHub PR", "state": state, "head": {"sha": "2" * 40}}

        async def comment(**kwargs):
            events.append(kwargs["body"])
            return {"html_url": "ok"}

        async def close(**kwargs):
            nonlocal state
            state = "closed"
            events.append("close")
            return {}

        github = SimpleNamespace(
            get_pull=pull, comment_pr=comment, close_pull=close,
            list_pull_comments=AsyncMock(return_value=[{"body": "GitHub comment"}]),
        )
        gitee = SimpleNamespace(list_pull_comments=AsyncMock(side_effect=httpx.ConnectError("offline")))
        factory = Mock(side_effect=lambda _, repo: {"github": github, "gitee": gitee}[repo.platform.value])
        monkeypatch.setattr("ai_coding_harness.tools.git.build_git_client", factory)
        tools = {t.name: t for t in build_main_tools(
            settings, SimpleNamespace(name="search"), SimpleNamespace(name="fetch"), db.owner, turn.runtime, database=db,
        )}
        boundary = BoundaryMiddleware(policy_for("orchestrate", settings), settings=settings, database=db,
                                      is_main=True, can_deliver=True)
        gate = WorkTaskBindingMiddleware(db)

        async def call(name, **args):
            request = ToolCallRequest(
                tool_call={"id": name, "name": name, "args": args}, tool=None, state=None,
                runtime=SimpleNamespace(context=turn),
            )

            async def execute(_):
                value = await tools[name].ainvoke(args, config=tool_config(turn))
                return ToolMessage(content=value, name=name, tool_call_id=name)

            async def checked(req):
                return await gate.awrap_tool_call(req, execute)

            return (await boundary.awrap_tool_call(request, checked)).text

        url = "https://github.com/owner/repo/pull/7"
        assert "REPOSITORY_REQUIRED" in await call("close_pr", number=7)
        assert "REPOSITORY_MISMATCH" in await call("get_pr_info", source=url, session_repo_id=a)
        assert "REPOSITORY_MISMATCH" in await call("list_pr_comments", number=7, session_repo_id=999)
        assert "INVALID_ARGUMENTS" in await call("get_pr_info", source=url, number=8)
        factory.assert_not_called()
        failed, comments, details = await asyncio.gather(
            call("list_pr_comments", number=7, session_repo_id=a),
            call("list_pr_comments", number=7, session_repo_id=b),
            call("get_pr_info", source=url),
        )
        assert "PR_QUERY_FAILED" in failed and "GitHub comment" in comments and "GitHub PR" in details
        async with db.session() as sql:
            saved = await dao.get_pull_request(sql, platform="github", owner="owner", repo="repo", number=7)
            assert saved and not await sql.scalar(select(WorkTask.id))
        review, _ = await _store(db, db.owner.db_id, stage="pr", pull_request_id=saved.id)
        key = db.owner.get_repository(b).repository_id, 7
        target = PrReviewTarget(saved.id, "main", "1" * 40, "topic", "2" * 40, "/missing")
        turn.repository_pr[b] = PrState(review_targets={key: target}, reports={key: review.id})
        args = {"number": 7, "body": "report", "review_id": review.id}
        assert "REVIEW_MISMATCH" in await call("comment_pr", session_repo_id=a, **args)
        async with db.session() as sql:
            (await sql.get(Review, review.id)).head_sha = ""
        assert "缺少有效的审查提交" in await call("comment_pr", session_repo_id=b, **args)
        async with db.session() as sql:
            (await sql.get(Review, review.id)).head_sha = target.head_sha
        assert "已发布" in await call("comment_pr", session_repo_id=b, **args)
        assert "已关闭" in await call("close_pr", session_repo_id=b, number=7, comment="reason")
        assert "未重复关闭" in await call("close_pr", session_repo_id=b, number=7, comment="reason")
        # A changed state without updated_at requires a second confirming read.
        assert events == ["read", "read", "report", "read", "reason", "close", "read", "read", "read"]
        blocked.assert_not_called()
        assert turn.workspace is None and not turn.resources and not turn.task_id and not turn.opened_task
        assert turn.session.target_binding is None
        async with db.session() as sql:
            assert not await sql.scalar(select(WorkTask.id))
        with pytest.raises(AssertionError, match="physical checkout"):
            await call("prepare_pr_review", number=7, session_repo_id=b)
        assert "TASK_REQUIRED" in await call("create_pr", title="t", body="b", session_repo_id=b)


async def test_concurrent_close_lost_response_and_revoked_access(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, uid):
        turn = _context(db)
        state = "open"

        async def read(**kwargs):
            return {"number": 7, "state": state, "updated_at": (
                "2026-12-10T00:00:00Z" if state == "open" else "2026-12-11T00:00:00Z"
            )}

        async def close(**kwargs):
            nonlocal state
            await asyncio.sleep(0)
            state = "closed"
            raise httpx.ReadTimeout("lost response")

        client = SimpleNamespace(get_pull=AsyncMock(side_effect=read), close_pull=AsyncMock(side_effect=close),
                                 comment_pr=AsyncMock(return_value={}))
        factory = Mock(return_value=client)
        monkeypatch.setattr("ai_coding_harness.tools.git.build_git_client", factory)
        tools = {t.name: t for t in build_pr_tools(
            Settings(_env_file=None), db.owner.repo, database=db, session_id=db.owner.db_id, user_id=uid,
        )}
        factory.assert_not_called()
        args = {"number": 7, "comment": "confirmed"}
        results = await asyncio.gather(*(tools["close_pr"].ainvoke(args, config=tool_config(turn)) for _ in range(2)))
        assert sum("已关闭" in result for result in results) == 1
        assert sum("未重复关闭" in result for result in results) == 1
        client.close_pull.assert_awaited_once()
        client.comment_pr.assert_awaited_once()
        assert client.get_pull.await_count == 3
        factory.reset_mock()
        async with db.session() as sql:
            user = await sql.get(User, uid)
            user.is_active = False
        for name, values in [
            ("get_pr_info", {"source": "owner/repo"}), ("list_pr_comments", {"number": 7}),
            ("comment_pr", {"number": 7, "body": "no"}), ("close_pr", args),
        ]:
            assert "REPOSITORY_MISMATCH" in await tools[name].ainvoke(values, config=tool_config(turn))
        factory.assert_not_called()
