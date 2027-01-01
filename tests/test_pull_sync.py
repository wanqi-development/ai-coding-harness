"""PR refresh and task completion with independent PostgreSQL transactions."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.db import dao
from ai_coding_harness.server.pull_tracking import PullTracker, refresh_task_pulls
from ai_coding_harness.tools.pr_client import PrLookupError
from tests.test_reviews import _database, add_binding, list_bindings, repository_index


def snapshot(state, day=None):
    data = {"number": 7, "state": state}
    if day:
        data["updated_at"] = f"2026-12-{day:02d}T12:00:00Z"
    return data


@pytest.mark.parametrize("day", [None, 12])
async def test_conflicts_and_stale_snapshots(tmp_path, day):
    async with _database(tmp_path) as (db, sid):
        client = SimpleNamespace(get_pull=AsyncMock())
        tracker = PullTracker(None, db, db.owner.repo, sid, client)
        await tracker.record(snapshot("open", 12))
        client.get_pull.return_value = snapshot("open", 12)
        with pytest.raises(PrLookupError):
            await tracker.record(snapshot("merged", day))
        client.get_pull.return_value = snapshot("closed", day)
        assert (await tracker.record(snapshot("closed", day))).state == "closed"
        assert (await tracker.record(snapshot("open", 13))).state == "open"
        with pytest.raises(PrLookupError):
            await tracker.record(snapshot("merged", 11))
        assert (await tracker.record(snapshot("merged", 14))).state == "merged"
        with pytest.raises(PrLookupError):
            await tracker.record(snapshot("open", 15))
        assert (await tracker.record(snapshot("merged", 14))).state == "merged"


async def test_concurrent_last_merges_and_refresh_failure(tmp_path):
    async with _database(tmp_path) as (db, sid):
        session = db.owner
        async with db.session() as sql:
            await add_binding(sql, session_id=sid, platform="gitee", owner="owner", name="other",
                              url="https://gitee.com/owner/other")
            session.repositories = repository_index(await list_bindings(sql, sid))
            ids = list(session.repositories)
            task = await dao.create_work_task(sql, session=session, session_repo_id=ids[0], repository_ids=ids,
                                              title="two", requirement_summary="two")
            task_id = task.id
            for key in ids:
                binding = session.get_repository(key)
                pr = await dao.upsert_pull_request(sql, platform=binding.platform, owner=binding.owner,
                                                   repo=binding.name, number=7, state="open")
                await dao.link_work_task_pull(sql, session=session, task_id=task_id, session_repo_id=key,
                                              pull_request_id=pr.id)
        client = SimpleNamespace(get_pull=AsyncMock(return_value={"error": "offline"}))

        def tracker(scoped):
            return PullTracker(None, db, scoped.repo, sid, client)

        with pytest.raises(ValueError):
            await refresh_task_pulls(db, session, task_id=task_id, factory=tracker)
        async with db.session() as sql:
            task = await dao.get_task_by_id(sql, session=session, task_id=task_id)
            assert task.status == "active" and all(r.pull.state == "open" for r in task.repositories)
        client.get_pull.return_value = snapshot("merged", 13)
        await asyncio.gather(*(tracker(session.for_repository(key)).lookup(7) for key in ids))
        async with db.session() as sql:
            task = await dao.get_task_by_id(sql, session=session, task_id=task_id)
            assert task.status == "merged"
            finished = task.finished_at
        await tracker(session.for_repository(ids[0])).lookup(7)
        async with db.session() as sql:
            assert (await dao.get_task_by_id(sql, session=session, task_id=task_id)).finished_at == finished


async def test_missing_pr_and_closed_task_never_auto_complete(tmp_path):
    async with _database(tmp_path) as (db, sid):
        session = db.owner
        async with db.session() as sql:
            await add_binding(sql, session_id=sid, platform="gitee", owner="owner", name="other",
                              url="https://gitee.com/owner/other")
            session.repositories = repository_index(await list_bindings(sql, sid))
            first, second = session.repositories
            task = await dao.create_work_task(sql, session=session, session_repo_id=first, repository_ids=[first, second],
                                              title="two", requirement_summary="two")
            task_id = task.id
            pr = await dao.upsert_pull_request(sql, platform="gitee", owner="owner", repo="repo",
                                               number=7, state="merged")
            await dao.link_work_task_pull(sql, session=session, task_id=task_id, session_repo_id=first,
                                          pull_request_id=pr.id)
            assert task.status == "active" and task.finished_at is None
            pr = await dao.upsert_pull_request(sql, platform="gitee", owner="owner", repo="other",
                                               number=7, state="closed")
            await dao.link_work_task_pull(sql, session=session, task_id=task_id, session_repo_id=second,
                                          pull_request_id=pr.id)
            assert task.status == "active"
            await dao.close_work_task(sql, session=session, task_id=task_id)
            finished = task.finished_at
        client = SimpleNamespace(get_pull=AsyncMock(return_value=snapshot("merged", 12)))
        await PullTracker(None, db, session.for_repository(second).repo, sid, client).lookup(7)
        async with db.session() as sql:
            task = await dao.get_task_by_id(sql, session=session, task_id=task_id)
            assert task.status == "closed" and task.finished_at == finished


async def test_close_refreshes_but_get_only_reads_local(tmp_path, monkeypatch):
    import json

    from ai_coding_harness.config import Settings
    from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
    from tests.turn_context import tool_config, turn_context

    async with _database(tmp_path) as (db, _):
        session = db.owner
        async with db.session() as sql:
            pr = await dao.upsert_pull_request(sql, platform="gitee", owner="owner", repo="repo",
                                               number=7, state="closed")
            task = await dao.create_work_task(sql, session=session, session_repo_id=db.binding_id,
                                              title="doc", requirement_summary="doc", pull_request_id=pr.id)
            task_id = task.id
        client = SimpleNamespace(get_pull=AsyncMock(return_value={"error": "offline"}))
        monkeypatch.setattr("ai_coding_harness.tools.git.build_git_client", lambda *_: client)
        context = WorkTaskContext(db, session, settings=Settings(_env_file=None))
        tools = {tool.name: tool for tool in build_work_task_tools(context)}
        config = tool_config(turn_context(session=session))
        result = await tools["getWorkTask"].ainvoke({"task_id": task_id}, config=config)
        assert json.loads(result)[0]["repositories"][0]["pr_state"] == "closed"
        client.get_pull.assert_not_awaited()
        args = {"task_id": task_id, "reason": "用户确认关闭"}
        result = await tools["closeWorkTask"].ainvoke(args, config=config)
        assert not json.loads(result)["ok"]
        client.get_pull.return_value = snapshot("open", 14)
        result = await tools["closeWorkTask"].ainvoke(args, config=config)
        assert not json.loads(result)["ok"]
        async with db.session() as sql:
            task = await dao.get_task_by_id(sql, session=session, task_id=task_id)
            assert task.status == "active" and task.repositories[0].pull.state == "open"
        client.get_pull.return_value = snapshot("closed", 15)
        result = await tools["closeWorkTask"].ainvoke(args, config=config)
        assert json.loads(result)["status"] == "closed"


async def test_detail_and_close_use_remote_state_before_writing(tmp_path, monkeypatch):
    from ai_coding_harness.config import Settings
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.tools.git import build_pr_tools
    from tests.turn_context import tool_config, turn_context

    async with _database(tmp_path) as (db, sid):
        client = SimpleNamespace(
            get_pull=AsyncMock(side_effect=[snapshot("open", 10), snapshot("open", 11),
                                           snapshot("closed", 12), snapshot("closed", 12)]),
            close_pull=AsyncMock(return_value={}), comment_pr=AsyncMock(return_value={}),
        )
        monkeypatch.setattr("ai_coding_harness.tools.git.build_git_client", lambda *_: client)
        tools = {t.name: t for t in build_pr_tools(Settings(_env_file=None), db.owner.repo,
                                                    session_id=sid, database=db)}
        config = tool_config(turn_context(session=db.owner, task=TaskContext(sid, db.binding_id, "/test")))
        url = db.owner.repo.web_url + "/pulls/7"
        await tools["get_pr_info"].ainvoke({"source": url}, config=config)
        client.get_pull.assert_awaited_once()
        for _ in range(2):
            await tools["close_pr"].ainvoke({"number": 7, "comment": "确认关闭"}, config=config)
        client.close_pull.assert_awaited_once()
        client.comment_pr.assert_awaited_once()
        async with db.session() as sql:
            row = await dao.get_pull_request(sql, platform="gitee", owner="owner", repo="repo", number=7)
            assert row.state == "closed"
