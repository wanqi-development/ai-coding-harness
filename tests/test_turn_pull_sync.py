"""New user turns discover merges independently from memory generation and task binding."""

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
from ai_coding_harness.server.pull_tracking import PullTracker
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


async def test_external_merge_full_pages_replay_and_failed_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(pull_sync, "_PAGE_SIZE", 2)
    async with _database(tmp_path) as (db, _):
        rid = db.owner.target_binding.repository_id
        client = platform()
        sync = service(db, client, branch="")
        first = [pull(90), pull(80, base="other")]
        client.list_pulls.side_effect = [first, {"error": "offline"}]
        await sync.run(db.owner)
        async with db.session() as sql:
            assert (await dao.get_memory_state(sql, repository_id=rid)).pr_scanned_until is None
            row = (await sql.scalars(select(PullRequest))).one()
            assert (row.number, row.source, row.session_id, row.plan_id) == (90, "external", None, None)
            assert row.memory_status == "pending" and row.synced_head_sha is None
            row.memory_status = "completed"
            row.memory_synced_at = datetime.now(UTC)
        # Explicit Gitee fallback. Even if the first page is old, inspect the rest.
        client.list_pulls.side_effect = [first, [pull(2, minutes=20)], first, [pull(2, minutes=20)]]
        await sync.run(db.owner)
        await sync.run(db.owner)
        async with db.session() as sql:
            rows = list(await sql.scalars(select(PullRequest).order_by(PullRequest.number)))
            assert [(p.number, p.memory_status) for p in rows] == [(2, "pending"), (90, "completed")]
            assert await sql.scalar(select(WorkTask)) is None
            state = await dao.get_memory_state(sql, repository_id=rid)
            assert state.pr_scanned_until == T0 + timedelta(minutes=20)
            assert state.commit_sha is None
        assert client.get_repo.await_count == 3
        client.get_pull.assert_not_awaited()


async def test_github_overlap_old_number_and_isolated_repository_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(pull_sync, "_PAGE_SIZE", 2)
    async with _database(tmp_path) as (db, _):
        other = await github(db)
        gh, ge = platform(), platform()
        ge.list_pulls.side_effect = TimeoutError
        sync = service(db, {"github": gh, "gitee": ge})
        gh.list_pulls.return_value = [pull(80, "closed", minutes=10)]
        await sync.run(db.owner)
        gh.list_pulls.side_effect = [
            [pull(99, "open", minutes=13), pull(80, "closed", minutes=8)],
            [{**pull(1, minutes=7), "state": "closed"}, pull(10, "closed")],
        ]
        await sync.run(db.owner)
        assert [call.kwargs["page"] for call in gh.list_pulls.await_args_list] == [1, 1, 2]
        assert all(call.kwargs["state"] == "all" for call in gh.list_pulls.await_args_list)
        assert db.owner.target_binding.platform == "gitee"
        async with db.session() as sql:
            row = (await sql.scalars(select(PullRequest))).one()
            assert (row.platform, row.number, row.state) == ("github", 1, "merged")
            assert (await dao.get_memory_state(sql, repository_id=other.repository_id)).pr_scanned_until == (
                T0 + timedelta(minutes=13)
            )
            rid = db.owner.target_binding.repository_id
            assert await dao.get_memory_state(sql, repository_id=rid) is None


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
            assert await dao.pending_memory_pulls(sql, repository_id=session.target_binding.repository_id) == []


async def test_independent_pending_merge_and_logical_turn_dedup(tmp_path):
    async with _database(tmp_path) as (db, _):
        session = db.owner
        rid = session.target_binding.repository_id
        client = platform()
        tracker = PullTracker(None, db, session.repo, session.db_id, client)
        client.get_pull.return_value = pull(7)
        _, row = await tracker.lookup(7)
        sync = service(db, client)
        token = current_logical_run.set("logical-1")
        try:
            await asyncio.gather(sync.run(session), sync.run(session))
            assert client.list_pulls.await_count == 1
            current_logical_run.set("logical-2")
            await sync.run(session)
        finally:
            current_logical_run.reset(token)
        assert client.list_pulls.await_count == 2
        async with db.session() as sql:
            assert [item.id for item in await dao.pending_memory_pulls(sql, repository_id=rid)] == [row.id]
            assert (await sql.get(PullRequest, row.id)).source == "unknown"


async def test_access_branch_and_wrong_remote_fail_closed(tmp_path):
    async with _database(tmp_path) as (db, user_id):
        session = db.owner
        client = platform()
        sync = service(db, client)
        await sync.run(replace(session, user_id=user_id + 1))
        client.get_branch.assert_not_awaited()
        client.get_branch.return_value = {"error": "invalid branch"}
        await sync.run(session)
        client.list_pulls.assert_not_awaited()
        client.get_branch.return_value = {"name": "main"}
        client.list_pulls.return_value = [
            {**pull(3), "base": {"ref": "main", "repo": {"full_name": "other/repo"}}},
        ]
        await sync.run(session)
        async with db.session() as sql:
            state = await dao.get_memory_state(sql, repository_id=session.target_binding.repository_id)
            assert state.pr_scanned_until is None
            assert await sql.scalar(select(PullRequest)) is None


@pytest.mark.parametrize("intent", ["plan", "qa", "coding", "skill-manager"])
async def test_before_main_agent_only_for_new_conversation_turns(tmp_path, monkeypatch, intent):
    async with _database(tmp_path) as (db, _):
        session = db.owner
        settings = Settings(_env_file=None, intent_history_turns=0)
        events = []

        async def sync(_session):
            events.append("sync")
            return True

        async def refresh(_session, _runtime, role):
            events.append(("refresh", role))
            return {}

        async def execute(*args, **kwargs):
            events.append("execute")
            yield {"type": "ai"}

        manager = SimpleNamespace(
            repository_memory=SimpleNamespace(refresh_pending=refresh),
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
        assert [frame async for frame in harness.chat(session, "hello")] == [{"type": "ai"}, {"type": "done"}]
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


async def test_page_updates_known_pulls_once_and_timeout_preserves_cursor(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        session = db.owner
        rid = session.target_binding.repository_id
        client = platform()
        sync = service(db, client)
        tracker = PullTracker(None, db, session.repo, session.db_id, client)
        await tracker.record(pull(4, "open"), source="agent", mark_synced=True)
        client.list_pulls.return_value = [pull(4, minutes=3), pull(9, minutes=2)]
        await sync.run(session)
        client.get_pull.assert_not_awaited()
        async with db.session() as sql:
            rows = await dao.list_pull_requests(sql, platform="gitee", owner="Owner", repo="REPO")
            assert [(r.number, r.source, r.state) for r in rows] == [(9, "external", "merged"), (4, "agent", "merged")]
            assert rows[1].synced_head_sha == "a" * 40

        async def stalled(**kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(pull_sync, "_REPO_TIMEOUT", 0.25)
        client.list_pulls.side_effect = stalled
        await asyncio.wait_for(sync.run(session), timeout=2)
        assert client.list_pulls.await_count == 2
        async with db.session() as sql:
            state = await dao.get_memory_state(sql, repository_id=rid)
            assert state.pr_scanned_until == T0 + timedelta(minutes=3)
