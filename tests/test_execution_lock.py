"""Execution leases against a real Redis instance with isolated keys."""

import asyncio
import os
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from ai_coding_harness.db.dao.execution_runs import ExecutionStatus
from ai_coding_harness.server.execution_lock import RedisRunLock
from tests.run_fakes import GatedService, StubSession, build_test_run_hub, chat_job


@pytest.fixture
async def clients():
    url = os.getenv("HARNESS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set HARNESS_TEST_REDIS_URL to an isolated Redis test instance")
    prefix = f"test-lock:{uuid4().hex}:"
    async with Redis.from_url(url) as first, Redis.from_url(url) as second:
        try:
            yield first, second, prefix
        finally:
            await second.delete(f"{prefix}run:s:lock")


async def test_contenders_and_renewal_across_multiple_ttls(clients):
    first, second, prefix = clients
    lost = asyncio.Event()
    locks = [RedisRunLock(client, prefix=prefix, ttl_seconds=1) for client in (first, second)]
    leases = await asyncio.gather(*(lock.acquire("s", on_lost=lost.set) for lock in locks))
    winner, = [lease for lease in leases if lease is not None]
    try:
        await asyncio.sleep(2.1)
        assert not lost.is_set()
        assert await locks[0].held("s")
        assert await locks[1].acquire("s", on_lost=lost.set) is None
    finally:
        await winner.release()
    assert winner._watchdog.done()
    assert not await locks[1].held("s")


@pytest.mark.parametrize("replace", [True, False])
async def test_expired_lease_cannot_renew_delete_or_reclaim(clients, replace):
    first, second, prefix = clients
    key = f"{prefix}run:s:lock"
    locks = RedisRunLock(first, prefix=prefix, ttl_seconds=2)
    lost = asyncio.Event()
    old = await locks.acquire("s", on_lost=lost.set)
    token = await second.get(key)
    await second.pexpire(key, 1)
    await asyncio.sleep(0.05)
    new = await locks.acquire("s", on_lost=lost.set) if replace else None
    try:
        if replace:
            assert new is not None
            assert await second.get(key) != token
        await asyncio.wait_for(lost.wait(), 2)
        await old.release()
        assert await locks.held("s") is replace
    finally:
        if new:
            await new.release()


@pytest.mark.parametrize("recover", [True, False])
async def test_disconnected_client_never_grants_or_renews_without_redis(clients, monkeypatch, recover):
    first, second, prefix = clients
    lock = RedisRunLock(first, prefix=prefix, ttl_seconds=1)
    lost = asyncio.Event()
    lease = await lock.acquire("s", on_lost=lost.set)
    attempted = asyncio.Event()
    offline = True
    connect = first.connection_pool.get_connection

    async def get_connection(*args, **kwargs):
        if offline:
            attempted.set()
            raise RedisConnectionError("simulated outage")
        return await connect(*args, **kwargs)

    try:
        await first.connection_pool.disconnect()
        monkeypatch.setattr(first.connection_pool, "get_connection", get_connection)
        await asyncio.wait_for(attempted.wait(), 1)
        assert await lock.acquire("s", on_lost=lost.set) is None
        assert await lock.held("s")
        if recover:
            offline = False
            await asyncio.sleep(1.1)
            assert not lost.is_set()
            assert await second.exists(f"{prefix}run:s:lock")
        else:
            await asyncio.wait_for(lost.wait(), 1)
            assert await second.exists(f"{prefix}run:s:lock")
    finally:
        await lease.release()
    assert lease._watchdog.done()


async def test_worker_stops_on_lock_loss_even_if_cancel_poll_is_slow(clients):
    first, second, prefix = clients
    lock = RedisRunLock(first, prefix=prefix, ttl_seconds=1)
    service = GatedService([{"type": "done"}])
    hub = build_test_run_hub(service, lock=lock, poll_interval=30)
    outcomes = []

    async def finalize(status, detail):
        outcomes.append(status)

    try:
        await hub.execute_job(StubSession(), chat_job("s", "hi"), finalize=finalize)
        await asyncio.sleep(0.05)
        await second.delete(f"{prefix}run:s:lock")
        await asyncio.wait_for(hub.wait("s"), 2)
        assert outcomes == [ExecutionStatus.INTERRUPTED]
        assert not await lock.held("s")
    finally:
        await hub.shutdown()
