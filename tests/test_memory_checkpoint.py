"""Real LangGraph PostgreSQL slots fenced by the repository's refresh claim."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from ai_coding_harness.db import dao
from ai_coding_harness.db.models import RepositoryIdentity
from ai_coding_harness.server.memory_checkpoint import CheckpointLost, RepositoryCheckpoint
from tests.postgres_database import postgres_dsn
from tests.test_memory_initialization import COMMIT, env  # noqa: F401
from tests.test_repository_memory_state import database  # noqa: F401

SHA = "a" * 40


async def claim(db, saver, *, rid=1, user=1, branch="main"):
    async with db.session() as session:
        row = await dao.ensure_memory_base(session, repository_id=rid, user_id=user, base_ref=branch)
        version = await dao.begin_memory_update(
            session, repository_id=rid, base_ref=branch, version=row.version,
            claim_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        return RepositoryCheckpoint(db, saver, rid, version, branch, row.commit_sha)


async def finish(cp, commit=None):
    async with cp.database.session() as db:
        await dao.finish_memory_update(
            db, repository_id=cp.repository_id, version=cp.version, commit_sha=commit,
        )


async def test_cross_worker_atomic_updates_and_cleanup(database):  # noqa: F811
    async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as first:
        await first.setup()
        cp = await claim(database, first)
        assert await cp.begin(SHA, "v1", force=False) is None
        with pytest.raises(CheckpointLost):
            await replace(cp, refresh_id="duplicate").begin(SHA, "v1", force=False)
        await asyncio.gather(*(cp.update(lambda old, i=i: (old or "") + str(i)) for i in range(5)))
        assert not await cp.cleanup(SHA)
        assert len([item async for item in first.alist(cp.config)]) == 1
        await finish(cp)

    async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as second:
        newer = await claim(database, second, user=2)
        assert newer.thread_id == cp.thread_id and newer.refresh_id != cp.refresh_id
        assert sorted(await newer.begin(SHA, "v1", force=False)) == list("01234")
        with pytest.raises(ValueError):
            await replace(cp, saver=second).update(lambda _: "stale")
        await finish(newer, SHA)
        assert not await replace(cp, saver=second).cleanup(SHA)
        assert await newer.cleanup(SHA)
        assert not await newer.cleanup(SHA)
        assert await second.aget_tuple(newer.config) is None


async def test_expiry_repository_isolation_and_invalidation(database):  # noqa: F811
    async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as saver:
        await saver.setup()
        cp = await claim(database, saver)
        await cp.begin(SHA, "old", force=False)
        await cp.update(lambda _: "partial")
        async with database.session() as db:
            db.add(RepositoryIdentity(id=2, platform="github", owner_key="team", name_key="second"))
            row = await dao.get_memory_state(db, repository_id=1, lock=True)
            row.claim_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        with pytest.raises(ValueError):
            await cp.update(lambda _: "expired")
        other = await claim(database, saver, rid=2)
        assert await other.begin(SHA, "old", force=False) is None
        await other.update(lambda _: "second")
        await finish(cp)
        for signature, force in (("new", False), ("new", True)):
            attempt = await claim(database, saver)
            assert await attempt.begin(SHA, signature, force=force) is None
            await attempt.update(lambda _: "replaced")
            await finish(attempt)
        switched = await claim(database, saver, branch="develop")
        assert await switched.begin(SHA, "new", force=False) is None
        assert (await other._read()).progress == "second"


@pytest.mark.parametrize("broken", [False, True])
async def test_publish_acknowledgement_cleanup_is_best_effort(env, broken, monkeypatch, caplog):  # noqa: F811
    async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as saver:
        await saver.setup()
        cp = await claim(env.db, saver, rid=env.rid, user=env.user_id)
        await cp.begin(COMMIT, "v1", force=False)
        await finish(cp)
        env.service.checkpointer = saver

        async def unavailable(thread_id):
            raise RuntimeError("internal-storage-details")

        if broken:
            monkeypatch.setattr(saver, "adelete_thread", unavailable)
        for _ in range(2):
            assert await env.service.ensure_initialized(env.session, env.runtime, "qa") == "ready"
        env.model.ainvoke.assert_awaited_once()
        assert (await cp._read() is not None) == broken
        assert ("恢复记录清理失败" in caplog.text) == broken
        assert "internal-storage-details" not in caplog.text
