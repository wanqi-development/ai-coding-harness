"""Atomic circuit-breaker state shared by model routing and the storage backends."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal, TypeVar
from uuid import uuid4

from ai_coding_harness.infra.redis_cache import RedisBacked

Outcome = Literal["success", "failure", "ignored"]
T = TypeVar("T")
PROBE_LEASE_SECONDS = 60


@dataclass(frozen=True)
class CircuitState:
    # Rotate on open, reopen and probe recovery to fence off older calls.
    generation: str = ""
    failures: int = 0
    opened_at: float | None = None
    probe_token: str = ""
    probe_until: float = 0.0


CircuitChange = Callable[[CircuitState, float, bool], tuple[CircuitState, T]]


@dataclass(frozen=True)
class CircuitTicket:
    key: str
    generation: str
    probe_token: str = ""
    local: bool = False


@dataclass(frozen=True)
class CircuitDecision:
    ticket: CircuitTicket | None
    failures: int = 0
    age_seconds: int = 0


@dataclass(frozen=True)
class CircuitTransition:
    state: Literal["open", "reopen", "closed"]
    failures: int


class CircuitStore:
    async def _update(
        self,
        key: str,
        change: CircuitChange[T],
        *,
        local: bool = False,
    ) -> T:
        raise NotImplementedError

    async def acquire(
        self, key: str, *, cooldown: float, lease_seconds: float,
    ) -> CircuitDecision:
        def change(
            state: CircuitState, now: float, local: bool,
        ) -> tuple[CircuitState, CircuitDecision]:
            if state.opened_at is None:
                if not state.generation:
                    state = replace(state, generation=uuid4().hex)
                return state, CircuitDecision(CircuitTicket(key, state.generation, local=local))
            age = now - state.opened_at
            if age < cooldown or state.probe_until > now:
                return state, CircuitDecision(None, state.failures, max(0, int(age)))
            token = uuid4().hex
            return (
                replace(state, probe_token=token, probe_until=now + lease_seconds),
                CircuitDecision(CircuitTicket(key, state.generation, token, local=local)),
            )

        return await self._update(key, change)

    @staticmethod
    def _owns_probe(state: CircuitState, ticket: CircuitTicket, now: float) -> bool:
        return (
            state.generation == ticket.generation
            and bool(ticket.probe_token)
            and state.probe_token == ticket.probe_token
            and state.probe_until > now
        )

    async def renew(self, ticket: CircuitTicket, *, lease_seconds: float) -> bool:
        def change(state: CircuitState, now: float, _local: bool) -> tuple[CircuitState, bool]:
            if not self._owns_probe(state, ticket, now):
                return state, False
            return replace(state, probe_until=now + lease_seconds), True

        return await self._update(ticket.key, change, local=ticket.local)

    async def complete(
        self, ticket: CircuitTicket, outcome: Outcome, *, threshold: int,
    ) -> CircuitTransition | None:
        def change(
            state: CircuitState, now: float, _local: bool,
        ) -> tuple[CircuitState, CircuitTransition | None]:
            if state.generation != ticket.generation:
                return state, None
            probing = bool(ticket.probe_token)
            if probing and not self._owns_probe(state, ticket, now):
                return state, None
            if not probing and state.opened_at is not None:
                return state, None
            if probing:
                state = replace(state, probe_token="", probe_until=0.0)
            if outcome == "ignored":
                return state, None
            if outcome == "success":
                if probing:
                    return CircuitState(generation=uuid4().hex), CircuitTransition("closed", 0)
                return replace(state, failures=0), None
            failures = state.failures + 1
            if not probing and failures < threshold:
                return replace(state, failures=failures), None
            return (
                CircuitState(generation=uuid4().hex, failures=failures, opened_at=now),
                CircuitTransition("reopen" if probing else "open", failures),
            )

        return await self._update(ticket.key, change, local=ticket.local)


class MemoryCircuitStore(CircuitStore):
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._states: dict[str, CircuitState] = {}
        self._clock = clock
        self._lock = asyncio.Lock()

    async def _update(self, key: str, change: CircuitChange[T], *, local: bool = False) -> T:
        async with self._lock:
            prior = self._states.get(key, CircuitState())
            state, result = change(prior, self._clock(), local)
            if state != prior:
                self._states[key] = state
            return result

    def clear(self) -> None:
        self._states.clear()


class RedisCircuitStore(RedisBacked, CircuitStore):
    """Use Redis time and WATCH/MULTI to serialize changes to each model circuit."""

    def __init__(
        self,
        client: Any,
        *,
        prefix: str = "harness:",
        ttl_seconds: int = 3600,
        cooldown_seconds: float = 60.0,
        guard_seconds: float = 15.0,
    ) -> None:
        super().__init__(
            client,
            what="熔断状态",
            cooldown_seconds=cooldown_seconds,
            guard_seconds=guard_seconds,
        )
        self._prefix = prefix
        self._ttl = ttl_seconds
        self._fallback = MemoryCircuitStore()

    async def _update(self, key: str, change: CircuitChange[T], *, local: bool = False) -> T:
        if local:
            return await self._fallback._update(key, change, local=True)
        redis_key = f"{self._prefix}circuit:v2:{key}"
        return await self.run(
            lambda: self._redis_update(redis_key, change),
            lambda: self._fallback._update(key, change, local=True),
        )

    async def _redis_update(self, key: str, change: CircuitChange[T]) -> T:
        from redis.exceptions import WatchError

        while True:
            try:
                async with self._redis.pipeline() as pipe:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    seconds, micros = await pipe.time()
                    prior = CircuitState(**json.loads(raw)) if raw else CircuitState()
                    state, result = change(prior, seconds + micros / 1_000_000, False)
                    if state != prior:
                        pipe.multi()
                        pipe.set(key, json.dumps(asdict(state)), ex=self._ttl)
                        await pipe.execute()
                    return result
            except WatchError:
                continue
