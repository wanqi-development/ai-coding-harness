"""Storage contracts for baseline ownership, scan progress and memory publication."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import RepositoryIdentity, User, WorkTask
from ai_coding_harness.server.pull_tracking import PullTracker
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.test_work_tasks import _database

NOW = datetime(2026, 12, 28, tzinfo=UTC)
BASE = {"repository_id": 1, "base_ref": "main"}
PULL = {"platform": "github", "owner": "Team", "repo": "Demo", "state": "merged"}


async def test_platform_snapshot_distinguishes_merge_commit_from_head(tmp_path):
    async with _database(tmp_path) as (storage, _):
        tracker = PullTracker(None, storage, storage.owner.repo, storage.owner.db_id, None)
        raw = {
            "number": 1, "state": "closed", "base": {"ref": "main"},
            "head": {"sha": "a" * 40}, "merge_commit_sha": "b" * 40,
            "updated_at": "2026-12-27T00:00:00Z",
        }
        closed = await tracker.record(raw)
        assert closed.memory_status is None and closed.merge_commit_sha is None
        merged = await tracker.record({
            **raw, "merged_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
        }, source="external")
        assert merged.merged_at == NOW and merged.memory_status == "pending"
        assert merged.merge_commit_sha == "b" * 40 and merged.head_sha == "a" * 40
        assert merged.synced_head_sha is None


@pytest.fixture
async def database():
    database = PostgresTestDatabase(Settings(_env_file=None, database_url=postgres_url()))
    try:
        await database.prepare()
        async with database.session() as db:
            db.add_all([
                User(id=1, username="owner"), User(id=2, username="other"),
                RepositoryIdentity(id=1, platform="github", owner_key="team", name_key="demo"),
            ])
        yield database
    finally:
        await database.dispose()


async def test_shared_baseline_does_not_follow_other_users(database):
    async with database.session() as db:
        state = await dao.ensure_memory_base(db, **BASE, user_id=1)
        assert state.status == "pending" and state.version == 0
        assert await dao.ensure_memory_base(db, **BASE, user_id=2) is state
        with pytest.raises(ValueError, match="不一致"):
            await dao.ensure_memory_base(db, repository_id=1, user_id=2, base_ref="dev")
        assert await dao.advance_memory_scan(db, **BASE, version=0, until=NOW)
        assert not await dao.advance_memory_scan(db, **BASE, version=0, until=NOW - timedelta(hours=1))
        version = await dao.begin_memory_update(db, **BASE, version=0)
        assert state.status == "initializing"
        await dao.finish_memory_update(db, repository_id=1, version=version, commit_sha="a" * 40)
        assert state.pr_scanned_until == NOW
        changed = await dao.ensure_memory_base(db, repository_id=1, user_id=1, base_ref="dev")
        assert changed.base_ref == "dev" and changed.status == "pending"
        assert changed.pr_scanned_until is changed.initialized_at is changed.commit_sha is None
        assert not await dao.advance_memory_scan(db, **BASE, version=version, until=NOW)
        assert changed.version > version


async def test_concurrent_creation_and_stale_results(database):
    async def claim():
        async with database.session() as db:
            row = await dao.ensure_memory_base(db, **BASE, user_id=1)
            return await dao.begin_memory_update(db, **BASE, version=row.version)

    results = await asyncio.gather(claim(), claim(), return_exceptions=True)
    assert results.count(1) == 1
    assert sum(isinstance(result, ValueError) for result in results) == 1
    async with database.session() as db:
        await dao.finish_memory_update(db, repository_id=1, version=1)
        retry = await dao.begin_memory_update(db, **BASE, version=1)
        with pytest.raises(ValueError, match="过期"):
            await dao.finish_memory_update(db, repository_id=1, version=1, commit_sha="a" * 40)
        await dao.finish_memory_update(db, repository_id=1, version=retry, commit_sha="b" * 40)
        refresh = await dao.begin_memory_update(db, **BASE, version=retry)
        row = await dao.get_memory_state(db, repository_id=1)
        assert row.status == "refreshing"
        await dao.finish_memory_update(db, repository_id=1, version=refresh)
        assert row.commit_sha == "b" * 40 and row.status == "failed" and row.last_error


async def test_external_and_owned_merges_acknowledged_only_after_publication(database):
    async with database.session() as db:
        await dao.ensure_memory_base(db, **BASE, user_id=1)
        agent = await dao.upsert_pull_request(
            db, **{**PULL, "state": "open"}, number=8, source="agent", head_sha="old",
            mark_synced=True, remote_updated_at=NOW - timedelta(hours=1),
        )
        assert agent.memory_status is None
        await dao.upsert_pull_request(
            db, **PULL, number=8, base_ref="main", source="external", merged_at=NOW,
            merge_commit_sha="a" * 40, remote_updated_at=NOW,
        )
        assert agent.source == "agent" and agent.synced_head_sha == "old"
        external = await dao.upsert_pull_request(
            db, **PULL, number=2, base_ref="main", source="external", merged_at=NOW + timedelta(hours=1),
        )
        other = await dao.upsert_pull_request(db, **PULL, number=4, base_ref="release")
        unrelated = await dao.upsert_pull_request(
            db, **{**PULL, "repo": "another"}, number=3, base_ref="main",
        )
        assert await dao.pending_memory_pulls(db, repository_id=1) == [agent, external]
        version = await dao.begin_memory_update(db, **BASE, version=0)
        for wrong in (other, unrelated):
            with pytest.raises(ValueError, match="不属于"):
                await dao.finish_memory_update(
                    db, repository_id=1, version=version, commit_sha="b" * 40,
                    covered_pull_ids=(agent.id, wrong.id),
                )
        assert agent.memory_status == "pending"
        await dao.finish_memory_update(
            db, repository_id=1, version=version, commit_sha="b" * 40,
            covered_pull_ids=(agent.id, external.id),
        )
    async with database.session() as db:
        repeated = await dao.upsert_pull_request(db, **PULL, number=8, source="external")
        assert repeated.memory_status == "completed" and repeated.memory_synced_at
        assert repeated.merged_at == NOW and repeated.merge_commit_sha == "a" * 40
        assert repeated.source == "agent" and repeated.synced_head_sha == "old"
        assert not await dao.pending_memory_pulls(db, repository_id=1)
        assert not await db.scalar(select(WorkTask.id))
