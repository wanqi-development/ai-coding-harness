"""Bounded background persistence and process-local shadow Profile caching."""

import asyncio
import json
import logging
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic, perf_counter

from sqlalchemy.exc import InterfaceError, OperationalError

from ai_coding_harness.db.dao.token_calibration import TokenCalibrationDAO
from ai_coding_harness.db.engine import Database

from .calibration import CalibrationProfile, CalibrationSample, build_profile, profile_key
from .types import TokenEstimate

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CachedProfile:
    profile: CalibrationProfile | None
    refresh_at: float
    verified: bool


class ShadowCalibration:
    """A single Worker owns this bounded queue and versioned in-memory cache."""

    def __init__(
        self,
        dao: TokenCalibrationDAO,
        *,
        queue_size: int = 256,
        ttl: float = 60.0,
        capacity: int = 512,
    ) -> None:
        self._dao = dao
        self._ttl = ttl
        self._capacity = capacity
        self._queue: asyncio.Queue[CalibrationSample | str] = asyncio.Queue(maxsize=queue_size)
        self._cache: OrderedDict[str, CachedProfile] = OrderedDict()
        self._refreshing: set[str] = set()
        self._worker: asyncio.Task | None = None
        self._closing = False
        self._processing = False
        self.stats: Counter[str] = Counter()

    def start(self) -> None:
        if self._worker is None and not self._closing:
            self._worker = asyncio.create_task(self._run(), name="token-calibration")

    def _enqueue(self, job: CalibrationSample | str) -> bool:
        if self._closing or self._worker is None:
            return False
        try:
            self._queue.put_nowait(job)
            return True
        except asyncio.QueueFull:
            self._count_event(
                "dropped_queue_full" if isinstance(job, CalibrationSample) else "refresh_queue_full"
            )
            return False

    def submit(self, sample: CalibrationSample) -> None:
        self._enqueue(sample)

    def estimate(self, original: TokenEstimate) -> TokenEstimate:
        key = profile_key(original.calibration_key)
        profile = self.profile(key)
        return (profile or build_profile(key, ())).estimate(original)

    def profile(self, key: str, *, require_fresh: bool = False) -> CalibrationProfile | None:
        entry = self._cache.get(key)
        stale = not entry or entry.refresh_at <= monotonic()
        if stale:
            if key not in self._refreshing and self._enqueue(key):
                self._refreshing.add(key)
            if entry and entry.profile is not None:
                self.stats["stale_profile_reads"] += 1
        if entry:
            self._cache.move_to_end(key)
        if entry is None or (require_fresh and (stale or not entry.verified)):
            return None
        return entry.profile

    def _put(
        self, key: str, profile: CalibrationProfile | None, *, delay: float | None = None
    ) -> None:
        previous = self._cache.get(key)
        verified = profile is not None
        if (
            previous
            and previous.profile is not None
            and (profile is None or profile.version < previous.profile.version)
        ):
            # A late refresh must not roll back an already published Profile.
            profile = previous.profile
            verified = False
        self._cache[key] = CachedProfile(
            profile, monotonic() + (self._ttl if delay is None else delay), verified
        )
        self._cache.move_to_end(key)
        if len(self._cache) > self._capacity:
            self._cache.popitem(last=False)

    def _count_event(self, event: str, amount: int = 1) -> None:
        self.stats[event] += amount
        count = self.stats[event]
        if count == amount or count & (count - 1) == 0:
            logger.warning("TOKEN_CALIBRATION %s count=%d", event, count)

    async def _write(self, sample: CalibrationSample) -> None:
        for attempt in range(2):
            try:
                started = perf_counter()
                async with asyncio.timeout(3):
                    profile = await self._dao.record(sample)
                if profile is not None:
                    self._put(profile.key, profile)
                self.stats["writes"] += 1
                logger.info(
                    "TOKEN_CALIBRATION_WRITE %s",
                    json.dumps(
                        {
                            "attempt_id": sample.attempt_id.hex,
                            "duration_ms": (perf_counter() - started) * 1000,
                        }
                    ),
                )
                return
            except (OperationalError, InterfaceError, TimeoutError):
                if attempt:
                    raise
                self.stats["write_retries"] += 1
                await asyncio.sleep(0.15)

    async def _run(self) -> None:
        while True:
            job = await self._queue.get()
            self._processing = True
            try:
                if isinstance(job, str):
                    async with asyncio.timeout(3):
                        profile = await self._dao.load(job)
                    self._put(job, profile)
                else:
                    await self._write(job)
            except Exception:  # noqa: BLE001 - isolate telemetry failures from the Worker
                if isinstance(job, str):
                    self._put(job, None, delay=min(5.0, self._ttl))
                    self._count_event("refresh_failed")
                else:
                    self._count_event("write_failed")
            finally:
                if isinstance(job, str):
                    self._refreshing.discard(job)
                self._processing = False
                self._queue.task_done()

    async def wait_idle(self) -> None:
        await self._queue.join()

    async def close(self, *, timeout: float = 8.0) -> None:
        self._closing = True
        if self._worker is None:
            return
        try:
            await asyncio.wait_for(self.wait_idle(), timeout)
        except TimeoutError:
            self._count_event("dropped_on_shutdown", self._queue.qsize() + int(self._processing))
        finally:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None
            while not self._queue.empty():
                self._queue.get_nowait()
                self._queue.task_done()
            self._refreshing.clear()


current_calibration: ContextVar[ShadowCalibration | None] = ContextVar(
    "token_shadow_calibration", default=None
)


@asynccontextmanager
async def open_shadow_calibration(database: Database) -> AsyncIterator[ShadowCalibration]:
    service = ShadowCalibration(TokenCalibrationDAO(database))
    service.start()
    token = current_calibration.set(service)
    try:
        yield service
    finally:
        current_calibration.reset(token)
        await service.close()


def use_cached_profile(estimate: TokenEstimate) -> TokenEstimate:
    service = current_calibration.get()
    return service.estimate(estimate) if service is not None else estimate
