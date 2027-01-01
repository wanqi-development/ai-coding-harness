"""New user turns check registered PRs independently from memory generation and task binding."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import PullRequest, WorkTask
from ai_coding_harness.server.intent import SOURCE_LLM, IntentDecision
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.server.pull_tracking import PullTracker, needs_pull_check
from ai_coding_harness.server.service import HarnessService
from ai_coding_harness.server.turn import chat, pull_sync, resume
from ai_coding_harness.server.turn.pull_sync import TurnPullSync
from ai_coding_harness.tools.gitee_client import GiteeClient
from ai_coding_harness.tools.github_client import GitHubClient
from tests.test_work_tasks import _database

T0 = datetime(2025, 12, 1, tzinfo=UTC)


def pull(number, state="merged", *, minutes=0, base="main"):
    stamp = (T0 + timedelta(minutes=minutes)).isoformat()
    return {
        "number": number, "state": state, "base": {"ref": base}, "updated_at": stamp,
        "merged_at": stamp if state == "merged" else None,
        "merge_commit_sha": "b" * 40 if state == "merged" else None,
        "head": {"sha": "a" * 40, "ref": "feature/x"},
    }


def platform():
    return SimpleNamespace(
        list_pulls=AsyncMock(return_value=[]), get_pull=AsyncMock(return_value={"error": "unexpected"}),
        get_branch=AsyncMock(return_value={"name": "main"}),
        get_repo=AsyncMock(return_value={"default_branch": "main"}),
    )


def service(db, client, *, branch="main"):
    def factory(scoped):
        settings = SimpleNamespace(default_branch_for=lambda _: branch)
        remote = client[scoped.target_binding.platform] if isinstance(client, dict) else client
        return PullTracker(settings, db, replace(scoped.repo, token="test"), scoped.db_id, remote)

    return TurnPullSync(db, SimpleNamespace(workspaces=SimpleNamespace(pull_tracker=factory)))


async def github(db):
    async with db.session() as sql:
        await add_binding(
            sql, session_id=db.owner.db_id, platform="github", owner="owner", name="repo",
            url="https://github.com/owner/repo",
        )
        bindings = await list_bindings(sql, db.owner.db_id)
        db.owner.repositories = repository_index(bindings)
        return next(b for b in bindings if b.platform == "github")


@pytest.mark.parametrize("client_type", [GitHubClient, GiteeClient])
async def test_only_registered_pulls_are_polled_open_first(tmp_path, client_type):
    async with _database(tmp_path) as (db, _):
        session = db.owner
        if client_type is GitHubClient:
            binding = await github(db)
            session = db.owner.for_repository(binding.id)
            session.repositories = {binding.id: binding}
        seen = []

        def handle(request):
            number = int(request.url.path.split("/")[-1])
            assert request.url.path.lower() == f"/repos/owner/repo/pulls/{number}"
            seen.append(number)
            return httpx.Response(200, json=pull(number, minutes=2))

        remote = client_type("https://example.test", replace(session.repo, token="test"),
                             transport=httpx.MockTransport(handle))
        tracker = PullTracker(None, db, session.repo, session.db_id, remote)
        await tracker.record(pull(1, "open"), source="agent", mark_synced=True)
        closed = await tracker.record(pull(2, "closed"))
        await tracker.record(pull(3))
        async with db.session() as sql:
            (await sql.get(PullRequest, closed.id)).last_synced_at = datetime.now(UTC) - timedelta(hours=2)
        sync = service(db, remote)
        result = await sync.run(session)
        assert not result[session.target_binding.repository_id]["reason"]
        await sync.run(session)
        assert seen == [1, 2]
        async with db.session() as sql:
            rows = await dao.list_pull_requests(sql, platform=session.target_binding.platform, owner="owner", repo="repo")
            assert [r.state for r in rows] == ["merged"] * 3
            assert (rows[-1].source, rows[-1].synced_head_sha) == ("agent", "a"*40)
            assert await dao.get_memory_state(sql, repository_id=session.target_binding.repository_id) is None


async def test_isolated_failure_compensates_only_failed_links(tmp_path):
    from ai_coding_harness.server.pull_tracking import refresh_task_pulls
    from tests.turn_context import turn_context

    async with _database(tmp_path) as (db, _):
        gh_binding = await github(db)
        session = db.owner
        turn = turn_context(session=session)
        gh, ge = platform(), platform()
        gh.get_pull.return_value = pull(7, "open", minutes=1)
        ge.get_pull.side_effect = TimeoutError("private error")
        sync = service(db, {"github": gh, "gitee": ge})
        async with db.session() as sql:
            task = await dao.create_work_task(sql, session=session, session_repo_id=db.binding_id,
                                              repository_ids=list(session.repositories), title="multi", requirement_summary="multi")
            for binding in session.repositories.values():
                row = await dao.upsert_pull_request(sql, platform=binding.platform, owner=binding.owner,
                                                    repo=binding.name, number=7, state="open", source="agent",
                                                    remote_updated_at=T0)
                await dao.link_work_task_pull(sql, session=session, task_id=task.id, session_repo_id=binding.id,
                                              pull_request_id=row.id)
        turn.pull_sync = await sync.run(session)
        assert turn.pull_sync[gh_binding.repository_id]["reason"] is None
        assert turn.pull_sync[session.target_binding.repository_id]["reason"] == "lookup_failed"
        assert "private" not in str(turn.pull_sync)
        ge.get_pull.side_effect = None
        ge.get_pull.return_value = pull(7, "closed", minutes=2)
        for _ in range(2):
            await refresh_task_pulls(db, session, task_id=task.id, turn=turn, factory=sync._manager.workspaces.pull_tracker)
        assert gh.get_pull.await_count == 1 and ge.get_pull.await_count == 2
        gh.list_pulls.assert_not_called()
        ge.list_pulls.assert_not_called()
        async with db.session() as sql:
            current = await dao.get_task_by_id(sql, session=session, task_id=task.id)
            assert current.status == "active" and {r.pull.state for r in current.repositories} == {"open", "closed"}


async def test_closed_reopens_then_non_target_merge_completes_task(tmp_path):
    async with _database(tmp_path) as (db, _):
        session = db.owner
        client = platform()
        sync = service(db, client)
        tracker = PullTracker(None, db, session.repo, session.db_id, client)
        pr = await tracker.record(pull(3, "closed", base="release"), source="agent")
        async with db.session() as sql:
            task = await dao.create_work_task(
                sql, session=session, session_repo_id=db.binding_id, title="delivery", requirement_summary="test",
            )
            await dao.link_work_task_pull(
                sql, session=session, task_id=task.id, session_repo_id=db.binding_id, pull_request_id=pr.id,
            )
        await sync.run(session)
        client.get_pull.assert_not_awaited()
        async with db.session() as sql:
            row = await sql.get(PullRequest, pr.id)
            row.last_synced_at = datetime.now(UTC) - timedelta(hours=2)
        client.get_pull.side_effect = [pull(3, "open", minutes=2, base="release"), pull(3, minutes=4, base="release")]
        await sync.run(session)
        async with db.session() as sql:
            assert (await sql.get(PullRequest, pr.id)).state == "open"
        await sync.run(session)
        async with db.session() as sql:
            assert (await sql.get(WorkTask, task.id)).status == "merged"
            row = (await sql.scalars(select(PullRequest))).one()
            assert (row.source, row.session_id, row.base_ref) == ("agent", session.db_id, "release")


async def test_timeout_and_invalid_response_preserve_known_state(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        session = db.owner
        rid = session.target_binding.repository_id
        client = platform()
        sync = service(db, client)
        tracker = PullTracker(None, db, session.repo, session.db_id, client)
        known = await tracker.record(pull(7, "open"), source="agent")
        client.get_pull.return_value = {**pull(7, minutes=1), "base": {"repo": {"full_name": "other/other"}}}
        result = await sync.run(session)
        assert result[rid]["failed"] == [known.id]
        client.get_pull.reset_mock()
        assert (await sync.run(replace(session, user_id=session.user_id+1)))[rid]["reason"] == "access"
        client.get_pull.assert_not_awaited()

        first = await tracker.record(pull(8, "open"), source="agent")

        async def stalled(**kwargs):
            if client.get_pull.await_count == 1:
                return pull(8, "open", minutes=1)
            await asyncio.Event().wait()

        monkeypatch.setattr(pull_sync, "_REPO_TIMEOUT", 1)
        client.get_pull.side_effect = stalled
        result = (await asyncio.wait_for(sync.run(session), 3))[rid]
        assert result["reason"] == "timeout"
        assert not needs_pull_check(result, first.id)
        assert needs_pull_check(result, known.id)
        async with db.session() as sql:
            assert (await sql.get(PullRequest, known.id)).state == "open"
            assert await sql.scalar(select(WorkTask)) is None


@pytest.mark.parametrize(("intent", "failure"), [
    ("plan", "pr"), ("qa", "pr"), ("coding", "pr"), ("coding", "memory"), ("skill-manager", None),
])
async def test_before_main_agent_only_for_new_conversation_turns(tmp_path, monkeypatch, intent, failure):
    async with _database(tmp_path) as (db, _):
        session = db.owner
        settings = Settings(_env_file=None, intent_history_turns=0)
        events = []

        started = asyncio.Event()

        async def sync(_session):
            events.append("sync")
            await asyncio.wait_for(started.wait(), 2)
            if failure == "pr":
                raise RuntimeError("sync unavailable")
            return {}

        async def refresh(_session, _runtime, role, *, turn, on_publish):
            assert turn.base_workspace == (_session, _runtime)
            expected = session.target_binding.repository_id if intent == "coding" else None
            assert turn.memory_refresh.manual_target == expected
            started.set()
            events.append(("refresh", role))
            if failure == "memory":
                raise RuntimeError("memory unavailable")
            return {}

        async def execute(*args, **kwargs):
            events.append("execute")
            yield {"type": "ai"}

        manager = SimpleNamespace(
            repository_memory=SimpleNamespace(refresh_changed=refresh),
            settings_for=lambda _: settings, ensure_runtime=AsyncMock(), get_agent=lambda *a: object(),
        )
        harness = HarnessService(settings=settings, manager=manager, database=db)
        monkeypatch.setattr(harness._intents, "detect", AsyncMock(return_value=IntentDecision(intent, SOURCE_LLM, "")))
        monkeypatch.setattr(harness._clarifications, "clear", AsyncMock())
        monkeypatch.setattr(harness._records, "record", AsyncMock())
        monkeypatch.setattr(harness._records, "name_session", AsyncMock())
        monkeypatch.setattr(harness._chat_turn._pull_sync, "run", sync)
        monkeypatch.setattr(harness._executor, "execute", execute)
        monkeypatch.setattr(chat, "inherited_checkpoint_messages", AsyncMock(return_value=[]))
        token = current_logical_run.set("logical")
        try:
            frames = [frame async for frame in harness.chat(session, "请刷新仓库记忆")]
            assert frames == [{"type": "ai"}, {"type": "done"}]
            if intent != "skill-manager":
                assert not harness._chat_turn._claim_turn(session)
                assert started.is_set()
        finally:
            current_logical_run.reset(token)
        role = "orchestrate" if intent == "coding" else intent
        assert events == (["execute"] if intent == "skill-manager" else ["sync", ("refresh", role), "execute"])
        events.clear()
        row = SimpleNamespace(run_id="original", resume_execution_id="resume")
        monkeypatch.setattr(resume.interrupts, "get_request", AsyncMock(return_value=row))
        monkeypatch.setattr(resume.interrupts, "matches_resume", lambda *_: True)
        monkeypatch.setattr(harness._resume_turn, "_resume_graph", execute)
        assert [frame async for frame in harness.resume_interrupt(session, "approval", "allow")] == [{"type": "ai"}]
        assert events == ["execute"]


@pytest.mark.parametrize("client", [GitHubClient, GiteeClient])
async def test_verify_new_target_as_one_branch_path_segment(client):
    def handle(request):
        assert request.url.raw_path == b"/repos/team/app/branches/release%2Fspring"
        return httpx.Response(200, json={"name": "release/spring"})

    remote = client("https://example.test", SimpleNamespace(token=""), transport=httpx.MockTransport(handle))
    branch = await remote.get_branch(owner="team", repo="app", branch="release/spring")
    assert branch["name"] == "release/spring"
