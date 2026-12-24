import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from ai_coding_harness.agent.tokens.calibration import CalibrationSample, build_profile, profile_key
from ai_coding_harness.agent.tokens.estimator import TokenEstimator
from ai_coding_harness.agent.tokens.model_observation import ObservedChatOpenAI
from ai_coding_harness.agent.tokens.persistence import ShadowCalibration, open_shadow_calibration
from ai_coding_harness.agent.tokens.types import TokenRoute
from ai_coding_harness.config import Settings
from ai_coding_harness.db.dao.token_calibration import TokenCalibrationDAO
from ai_coding_harness.db.engine import Database
from ai_coding_harness.db.models import TokenCalibrationProfile, TokenUsageSample
from tests.postgres_database import PostgresTestDatabase, postgres_url

_NOW = datetime(2026, 12, 20, tzinfo=UTC)
_IDENTITY = ("gateway", "chat_completions", "model", "o200k_base", "vocab-1", "counter-1")
_KEY = profile_key(_IDENTITY)


def _sample(i=0, *, actual=2000, eligible=True, identity=_IDENTITY):
    return CalibrationSample(
        attempt_id=uuid4(),
        logical_call_id=uuid4(),
        calibration_key=profile_key(identity),
        route_identity=identity,
        requested_model=identity[2],
        resolved_model=identity[2],
        started_at=_NOW,
        completed_at=_NOW + timedelta(seconds=i),
        legacy_raw_tokens=1200,
        legacy_calibrated_tokens=1500,
        estimated_tokens=1000,
        calibrated_tokens=1000,
        conservative_tokens=1250,
        profile_version=0,
        ratio=1,
        margin=0.25,
        actual_tokens=actual,
        output_tokens=10 if actual else None,
        cached_input_tokens=0 if actual else None,
        usage_source="langchain" if actual else None,
        eligible=eligible,
        skip_reason=None if eligible else "missing_usage",
    )


@pytest.fixture
async def database():
    settings = Settings(_env_file=None, database_url=postgres_url())
    db = PostgresTestDatabase(settings)
    await db.prepare()
    try:
        yield db, settings
    finally:
        await db.dispose()


async def _sample_count(db):
    async with db.session() as session:
        return await session.scalar(select(func.count()).select_from(TokenUsageSample))


async def test_two_engines_concurrent_first_write_and_rolling_window(database):
    db, settings = database
    other = Database(settings)
    try:
        first, second = TokenCalibrationDAO(db), TokenCalibrationDAO(other)
        limit = asyncio.Semaphore(8)

        async def write(index):
            async with limit:
                return await (first if index % 2 == 0 else second).record(
                    _sample(index, actual=1000 + index * 10)
                )

        await asyncio.gather(*(write(index) for index in range(51)))
        await first.record(_sample(52, actual=None, eligible=False))
        stored = await second.load(_KEY)
        assert await _sample_count(db) == 52
        assert stored.sample_count == 50
        assert stored.estimated_sum == 50000
        assert stored.actual_sum == sum(1000 + index * 10 for index in range(1, 51))
        assert stored.ratio == stored.actual_sum / stored.estimated_sum
    finally:
        await other.dispose()


async def test_concurrent_duplicate_same_attempt_is_idempotent(database):
    db, settings = database
    other = Database(settings)
    try:
        dao = TokenCalibrationDAO(db)
        sample = _sample()
        left, right = await asyncio.gather(
            dao.record(sample), TokenCalibrationDAO(other).record(sample)
        )
        assert left == right
        assert left.version == left.sample_count == 1
        assert await _sample_count(db) == 1

        moved_identity = (*_IDENTITY[:4], "other-version", _IDENTITY[-1])
        conflicting = replace(
            sample, route_identity=moved_identity, calibration_key=profile_key(moved_identity)
        )
        assert await dao.record(conflicting) is None
        assert await dao.load(conflicting.calibration_key) is None
        assert await dao.load(_KEY) == left
    finally:
        await other.dispose()


async def test_out_of_order_and_same_completion_timestamp(database):
    db, _ = database
    dao = TokenCalibrationDAO(db)
    for i in range(50):
        original = await dao.record(_sample(10, actual=1001 + i))
    older = await dao.record(_sample(9, actual=9000))
    assert older == original
    same_time = await dao.record(_sample(10, actual=9000))
    assert same_time.version == original.version + 1
    assert same_time.sample_count == 50
    assert same_time.actual_sum == original.actual_sum - 1001 + 9000
    assert await _sample_count(db) == 52


async def test_transaction_failure_rolls_back_sample_and_profile(database):
    db, _ = database

    class AbortCommit:
        @asynccontextmanager
        async def session(self):
            async with db.session() as session:
                yield session
                await session.flush()
                raise RuntimeError("before commit")

    dao = TokenCalibrationDAO(db)
    before = await dao.record(_sample())
    with pytest.raises(RuntimeError, match="before commit"):
        await TokenCalibrationDAO(AbortCommit()).record(_sample(1, actual=5000))
    assert await dao.load(_KEY) == before
    assert await _sample_count(db) == 1


async def test_different_keys_do_not_wait_for_route_lock(database):
    db, _ = database
    dao = TokenCalibrationDAO(db)
    await dao.record(_sample())
    identity_b = (*_IDENTITY[:4], "fallback-version", _IDENTITY[-1])
    async with db.session() as session:
        await session.execute(
            select(TokenCalibrationProfile)
            .where(TokenCalibrationProfile.calibration_key == _KEY)
            .with_for_update()
        )
        independent = await asyncio.wait_for(dao.record(_sample(identity=identity_b)), timeout=3)
    assert independent.key == profile_key(identity_b) and independent.version == 1


async def test_restart_recovers_distinct_route_profiles(database):
    db, settings = database
    identity_b = (*_IDENTITY[:4], "fallback-version", _IDENTITY[-1])
    route = TokenRoute("gateway", "chat_completions", "model")
    raw = TokenEstimator().estimate_request(
        route, {"messages": [{"role": "user", "content": "hello"}]}
    )
    route_a_estimate = replace(raw, calibration_key=_IDENTITY, raw_tokens=4000)
    route_b_estimate = replace(raw, calibration_key=identity_b, raw_tokens=4000)
    async with open_shadow_calibration(db) as initial:
        for i in range(5):
            initial.submit(_sample(i))
            initial.submit(_sample(i, actual=3000, identity=identity_b))
        await initial.wait_idle()
        assert initial.estimate(route_a_estimate).calibrated_tokens == 8000

    restarted_db = Database(settings)
    try:
        async with open_shadow_calibration(restarted_db) as restarted:
            assert restarted.estimate(route_a_estimate).sample_count == 0
            assert restarted.estimate(route_b_estimate).sample_count == 0
            await restarted.wait_idle()
            a = restarted.estimate(route_a_estimate)
            b = restarted.estimate(route_b_estimate)
            assert a.calibrated_tokens == 8000 and a.profile_version == 5
            assert b.calibrated_tokens == 12000 and b.profile_version == 5
            assert restarted.estimate(route_a_estimate) == a
    finally:
        await restarted_db.dispose()


async def test_shadow_adapter_persists_actual_sample_and_uses_committed_profile(database):
    db, _ = database
    requests = []
    secret_text = "敏感内容不会入库 " * 1000

    def endpoint(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "id",
                "model": "model",
                "object": "chat.completion",
                "created": 0,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 4000, "completion_tokens": 2, "total_tokens": 4002},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        model = ObservedChatOpenAI(
            model="model",
            base_url="https://local.test/v1",
            api_key="placeholder",
            http_async_client=client,
            max_retries=0,
        )
        async with open_shadow_calibration(db) as service:
            for _ in range(6):
                assert (await model.ainvoke(secret_text)).content == "ok"
                await service.wait_idle()
            await model.ainvoke("small request")

    async with db.session() as session:
        rows = list(await session.scalars(select(TokenUsageSample).order_by(TokenUsageSample.id)))
    assert len(rows) == 7 and len(requests) == 7
    assert requests[0] == requests[5]
    assert all(row.eligible and row.actual_tokens == 4000 for row in rows[:6])
    assert rows[0].profile_version == 0 and rows[0].margin == 0.25
    assert rows[5].profile_version == 5 and rows[5].calibrated_tokens == 4000
    assert not rows[-1].eligible and rows[-1].skip_reason == "below_sample_threshold"
    assert secret_text.strip() not in repr([row.route_identity for row in rows])


async def test_worker_refresh_reloads_updates_from_another_engine(database, monkeypatch):
    db, settings = database
    clock = [1.0]
    monkeypatch.setattr("ai_coding_harness.agent.tokens.persistence.monotonic", lambda: clock[0])
    raw = replace(
        TokenEstimator().estimate_request(TokenRoute("gateway", "chat_completions", "model"), {}),
        calibration_key=_IDENTITY,
        raw_tokens=1000,
    )
    reader = ShadowCalibration(TokenCalibrationDAO(db), ttl=2)
    reader.start()
    other = Database(settings)
    try:
        assert reader.estimate(raw).sample_count == 0
        await reader.wait_idle()
        writer = TokenCalibrationDAO(other)
        for i in range(5):
            await writer.record(_sample(i))
        clock[0] += 3
        assert reader.estimate(raw).sample_count == 0
        await reader.wait_idle()
        assert reader.estimate(raw).calibrated_tokens == 2000
    finally:
        await reader.close()
        await other.dispose()


def _prediction():
    return replace(
        TokenEstimator().estimate_request(TokenRoute("gateway", "chat_completions", "model"), {}),
        calibration_key=_IDENTITY,
        raw_tokens=1000,
    )


async def test_stale_refresh_and_database_failure_keep_newest_cache(monkeypatch):
    clock = [1.0]
    monkeypatch.setattr("ai_coding_harness.agent.tokens.persistence.monotonic", lambda: clock[0])
    current = build_profile(_KEY, [(1000, 3000)] * 5, version=7)

    class SimulatedDAO:
        fail = False

        async def load(self, _key):
            if self.fail:
                raise RuntimeError("database unavailable")
            return build_profile(_KEY, [(1000, 1000)] * 5, version=6)

        async def record(self, _sample):
            return current

    dao = SimulatedDAO()
    service = ShadowCalibration(dao, ttl=2)
    service.start()
    try:
        service.submit(_sample())
        await service.wait_idle()
        for fail in (False, True):
            dao.fail = fail
            clock[0] += 3
            assert service.estimate(_prediction()).profile_version == 7
            await service.wait_idle()
            estimate = service.estimate(_prediction())
            assert estimate.profile_version == 7 and estimate.calibrated_tokens == 3000
            assert service.profile(_KEY, require_fresh=True) is None
        assert service.stats["refresh_failed"] == 1
    finally:
        await service.close()


async def test_bounded_queue_never_waits_for_postgresql_and_drains_on_shutdown():
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowDAO:
        writes = 0

        async def record(self, _sample):
            started.set()
            await release.wait()
            self.writes += 1

    dao = SlowDAO()
    service = ShadowCalibration(dao, queue_size=1)
    service.start()
    service.submit(_sample())
    await started.wait()
    service.submit(_sample(1))
    service.submit(_sample(2))
    assert service.stats["dropped_queue_full"] == 1
    assert service.estimate(_prediction()).calibrated_tokens == 1000
    release.set()
    await service.close()
    assert dao.writes == 2


async def test_write_timeout_is_retried_once_and_does_not_escape_background_job():
    class UnavailableDAO:
        calls = 0

        async def record(self, _sample):
            self.calls += 1
            raise TimeoutError()

    dao = UnavailableDAO()
    service = ShadowCalibration(dao)
    service.start()
    try:
        service.submit(_sample())
        await service.wait_idle()
        assert dao.calls == 2
        assert service.stats["write_retries"] == service.stats["write_failed"] == 1
    finally:
        await service.close()
