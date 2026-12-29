"""Storage contracts for baseline ownership and memory publication."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import RepositoryIdentity, User
from ai_coding_harness.server.memory_read import claim_expired
from ai_coding_harness.server.pull_tracking import PullTracker
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.test_work_tasks import _database

NOW = datetime(2026, 12, 28, tzinfo=UTC)
BASE = {"repository_id": 1, "base_ref": "main"}


async def test_platform_snapshot_distinguishes_merge_commit_from_head(tmp_path):
    async with _database(tmp_path) as (storage, _):
        tracker = PullTracker(None, storage, storage.owner.repo, storage.owner.db_id, None)
        raw = {
            "number": 1, "state": "closed", "base": {"ref": "main"},
            "head": {"sha": "a" * 40}, "merge_commit_sha": "b" * 40,
            "updated_at": "2026-12-27T00:00:00Z",
        }
        closed = await tracker.record(raw)
        assert closed.merge_commit_sha is None
        merged = await tracker.record({
            **raw, "merged_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
        }, source="external")
        assert merged.merged_at == NOW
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
        version = await dao.begin_memory_update(db, **BASE, version=0)
        assert state.status == "initializing"
        await dao.finish_memory_update(db, repository_id=1, version=version, commit_sha="a" * 40)
        assert state.commit_sha == "a" * 40
        changed = await dao.ensure_memory_base(db, repository_id=1, user_id=1, base_ref="dev")
        assert changed.base_ref == "dev" and changed.status == "pending"
        assert changed.initialized_at is changed.commit_sha is None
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


async def test_writer_expiry_controls_reclaim_and_publication(database):
    now = datetime.now(UTC)
    async with database.session() as db:
        row = await dao.ensure_memory_base(db, **BASE, user_id=1)
        version = await dao.begin_memory_update(db, **BASE, version=0, claim_expires_at=now + timedelta(minutes=4))
        row.updated_at = now - timedelta(days=1)
        assert not claim_expired(row, 1)
        expiry = now + timedelta(minutes=11)
        await dao.reschedule_memory_update(db, repository_id=1, version=version, claim_expires_at=expiry)
        assert row.claim_expires_at == expiry
        row.claim_expires_at = now - timedelta(seconds=1)
        await db.flush()
        assert claim_expired(row, 9999)
        with pytest.raises(ValueError, match="过期"):
            await dao.finish_memory_update(db, repository_id=1, version=version, commit_sha="a" * 40)
        await dao.finish_memory_update(db, repository_id=1, version=version)
        assert row.claim_expires_at is None
        next_version = await dao.begin_memory_update(db, **BASE, version=version, claim_expires_at=expiry)
        with pytest.raises(ValueError, match="过期"):
            await dao.reschedule_memory_update(db, repository_id=1, version=version, claim_expires_at=expiry)
        await dao.finish_memory_update(db, repository_id=1, version=next_version, commit_sha="b" * 40)
        assert row.claim_expires_at is None
