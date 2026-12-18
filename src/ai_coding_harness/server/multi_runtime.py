"""Redis-backed runtime assembly for gateway and Agent workers."""

import os
import socket
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import cast

from ai_coding_harness.config import Settings
from ai_coding_harness.infra.circuit import PROBE_LEASE_SECONDS, RedisCircuitStore
from ai_coding_harness.infra.redis_cache import build_redis, command_guard_seconds
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.interrupts.delivery import delivery_loop
from ai_coding_harness.server.run_queue import RedisRunQueue
from ai_coding_harness.server.run_store import RedisRunLock
from ai_coding_harness.server.runtime import Runtime, open_runtime
from ai_coding_harness.server.stream_run_buffer import RedisStreamRunBuffer
from ai_coding_harness.server.worker_runs import WorkerRunHub
from ai_coding_harness.session.session_cache import build_session_cache


def get_settings() -> Settings:
    settings = Settings()
    settings.validate_deployment()
    if not settings.redis_url:
        raise ValueError("Multi Worker 必须配置 REDIS_URL")
    settings.redis_required = True
    return settings


@asynccontextmanager
async def _open_multi_runtime(
    settings: Settings, *, worker: bool,
) -> AsyncIterator[Runtime[GatewayRunHub | WorkerRunHub]]:
    settings.validate_deployment()
    if not settings.redis_url:
        raise ValueError("Multi Worker 必须配置 REDIS_URL")
    settings.redis_required = True
    redis = await build_redis(settings)
    if redis is None:
        raise RuntimeError("分布式 Agent 输出与任务队列需要可用的 Redis")
    try:
        buffer = RedisStreamRunBuffer(
            redis, prefix=settings.redis_prefix,
            ttl_seconds=settings.run_buffer_ttl_seconds,
            max_frames=settings.run_buffer_max_frames,
        )
        lock = RedisRunLock(
            redis, prefix=settings.redis_prefix,
            ttl_seconds=settings.run_lock_ttl_seconds,
            cooldown_seconds=settings.redis_degrade_cooldown_seconds,
            guard_seconds=command_guard_seconds(settings),
        )
        queue = RedisRunQueue(
            redis, prefix=settings.redis_prefix, stream=settings.run_job_stream,
            group=settings.run_job_group, claim_idle_ms=settings.run_job_claim_idle_ms,
            marker_ttl_seconds=settings.run_buffer_ttl_seconds,
            active_ttl_seconds=max(60, settings.run_lock_ttl_seconds),
        )
        circuit = RedisCircuitStore(
            redis, prefix=settings.redis_prefix,
            ttl_seconds=max(3600, int(settings.fallback_circuit_cooldown_seconds) + PROBE_LEASE_SECONDS),
            cooldown_seconds=settings.redis_degrade_cooldown_seconds,
            guard_seconds=command_guard_seconds(settings),
        )

        def make_runs(service, database) -> WorkerRunHub | GatewayRunHub:
            if worker:
                return WorkerRunHub(
                    service, buffer=buffer, lock=lock,
                    poll_interval=settings.run_poll_interval_seconds,
                    renew_interval=max(settings.run_lock_ttl_seconds / 4, 1.0),
                    text_batch_chars=settings.sse_text_batch_chars,
                    text_batch_flush_seconds=settings.sse_text_flush_ms / 1000,
                )
            return GatewayRunHub(queue=queue, buffer=buffer, lock=lock, database=database)

        worker_log_id = f"{socket.gethostname()}-{os.getpid()}" if worker else None
        async with open_runtime(
            settings, make_runs=make_runs, session_cache=build_session_cache(redis, settings),
            circuit_store=circuit, redis=redis, run_jobs=queue, worker_log_id=worker_log_id,
        ) as runtime:
            if isinstance(runtime.runs, GatewayRunHub):
                async with delivery_loop(runtime.database, runtime.runs):
                    yield runtime
            else:
                yield runtime
    finally:
        await redis.aclose()


def open_http_runtime(settings: Settings) -> AbstractAsyncContextManager[Runtime[GatewayRunHub]]:
    return cast("AbstractAsyncContextManager[Runtime[GatewayRunHub]]", _open_multi_runtime(settings, worker=False))


def open_worker_runtime(settings: Settings) -> AbstractAsyncContextManager[Runtime[WorkerRunHub]]:
    return cast("AbstractAsyncContextManager[Runtime[WorkerRunHub]]", _open_multi_runtime(settings, worker=True))
