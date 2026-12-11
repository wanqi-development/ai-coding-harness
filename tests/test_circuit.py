"""Circuit state transitions and cross-worker Redis coordination."""

from __future__ import annotations

import asyncio

from ai_coding_harness.infra.circuit import (
    CircuitStore,
    CircuitTicket,
    MemoryCircuitStore,
    RedisCircuitStore,
)
from tests.fake_redis import FakeRedis

KEY = "primary"


async def _admit(store: CircuitStore) -> CircuitTicket:
    decision = await store.acquire(KEY, cooldown=60, lease_seconds=60)
    assert decision.ticket is not None
    return decision.ticket


async def test_concurrent_worker_failures_both_count_and_only_one_worker_gets_the_probe() -> None:
    redis = FakeRedis(round_trip=True)
    a, b = RedisCircuitStore(redis), RedisCircuitStore(redis)
    first, second = await asyncio.gather(_admit(a), _admit(b))

    results = await asyncio.gather(
        a.complete(first, "failure", threshold=2),
        b.complete(second, "failure", threshold=2),
    )
    assert [result.state for result in results if result is not None] == ["open"]
    blocked = await b.acquire(KEY, cooldown=60, lease_seconds=60)
    assert blocked.ticket is None
    assert blocked.failures == 2

    redis.advance(61)
    probes = await asyncio.gather(
        a.acquire(KEY, cooldown=60, lease_seconds=60),
        b.acquire(KEY, cooldown=60, lease_seconds=60),
    )
    [probe] = [decision.ticket for decision in probes if decision.ticket is not None]
    assert probe.probe_token
    recovered = await b.complete(probe, "success", threshold=2)
    assert recovered and recovered.state == "closed"
    assert not (await _admit(a)).probe_token


async def test_late_closed_request_cannot_change_the_new_generation() -> None:
    clock = [100.0]
    store = MemoryCircuitStore(lambda: clock[0])
    old = await _admit(store)
    opened = await store.complete(await _admit(store), "failure", threshold=1)
    assert opened and opened.state == "open"

    assert await store.complete(old, "success", threshold=1) is None
    assert (await store.acquire(KEY, cooldown=60, lease_seconds=60)).ticket is None
    clock[0] += 60
    recovered = await store.complete(await _admit(store), "success", threshold=1)
    assert recovered and recovered.state == "closed"
    assert await store.complete(old, "failure", threshold=1) is None
    assert not (await _admit(store)).probe_token


async def test_probes_renew_expire_and_release_without_accepting_stale_results() -> None:
    redis = FakeRedis()
    store = RedisCircuitStore(redis)
    await store.complete(await _admit(store), "failure", threshold=1)
    redis.advance(61)
    first = await _admit(store)
    redis.advance(40)
    assert await store.renew(first, lease_seconds=60)
    redis.advance(30)
    assert (await store.acquire(KEY, cooldown=60, lease_seconds=60)).ticket is None

    redis.advance(31)
    second = await _admit(store)
    assert second.probe_token != first.probe_token
    assert not await store.renew(first, lease_seconds=60)
    assert await store.complete(first, "success", threshold=1) is None
    assert (await store.acquire(KEY, cooldown=60, lease_seconds=60)).ticket is None

    assert await store.complete(second, "ignored", threshold=1) is None
    assert (await _admit(store)).probe_token


async def test_unavailable_redis_falls_back_to_local_and_keeps_local_tickets_separate() -> None:
    redis = FakeRedis()
    store = RedisCircuitStore(redis)
    redis.fail_next()

    ticket = await _admit(store)
    assert ticket.local and store.degraded
    opened = await store.complete(ticket, "failure", threshold=1)
    assert opened and opened.state == "open"
    assert (await store.acquire(KEY, cooldown=60, lease_seconds=60)).ticket is None
    assert redis.keys() == []
