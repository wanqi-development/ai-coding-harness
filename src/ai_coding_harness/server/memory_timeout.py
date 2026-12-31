"""Deadlines for a synchronous refresh, including time spent waiting for a slot."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from time import perf_counter

import anthropic
import httpx
import openai
from langchain.agents.middleware import ModelRequest

from ai_coding_harness.agent.middleware.fallback import FallbackMiddleware
from ai_coding_harness.agent.model_errors import model_retry_policy
from ai_coding_harness.config import Settings

from .memory_progress import record, usage


class RefreshBudget:
    def __init__(self, settings: Settings, trigger: str, force: bool, started: float):
        self.settings = settings
        self.started = started
        self.start_utc = datetime.now(UTC) - timedelta(seconds=asyncio.get_running_loop().time() - started)
        self.seconds = (
            settings.memory_auto_timeout_seconds if trigger == "branch" else
            settings.memory_rebuild_timeout_seconds if force else
            settings.memory_initial_timeout_seconds if trigger == "initial" else
            settings.memory_manual_timeout_seconds
        )
        self.timer = asyncio.timeout_at(started + self.seconds)

    def switch(self, seconds: float) -> None:
        now = asyncio.get_running_loop().time()
        if now >= self.started + min(self.seconds, seconds):
            raise TimeoutError
        self.seconds = seconds
        self.timer.reschedule(self.started + seconds)

    @property
    def claim_expires_at(self) -> datetime:
        return self.start_utc + timedelta(seconds=self.seconds + self.settings.memory_claim_grace_seconds)


class MemoryModel:
    """Bound each invocation, including streaming and adapters, inside the refresh deadline."""

    def __init__(self, client, timeout: float, slots: asyncio.Semaphore, *, router: FallbackMiddleware | None = None):
        self.client = client
        self.timeout = timeout
        self.slots = slots
        self.router = router
        self.retry = model_retry_policy()

    async def ainvoke(self, messages=None, **kwargs):
        request = ModelRequest(model=self.client, messages=messages if messages is not None else [])

        attempts = {"primary": 0, "fallback": 0}

        async def send(current):
            route = "primary" if current.model is self.client else "fallback"
            attempts[route] += 1
            start = perf_counter()
            reply = None
            try:
                async with asyncio.timeout(self.timeout):
                    if messages is None:
                        reply = await current.model.ainvoke(**kwargs)
                    else:
                        reply = await current.model.ainvoke(current.messages, **kwargs)
                    return reply
            finally:
                record("model", route=route, attempt=attempts[route],
                       status="success" if reply is not None else "failed",
                       duration_ms=int((perf_counter() - start) * 1000),
                       input_tokens=usage(reply, "input_tokens"), output_tokens=usage(reply, "output_tokens"),
                       total_tokens=usage(reply, "total_tokens"))

        async def attempt(current):
            return await self.retry.awrap_model_call(current, send)

        # One circuit outcome per exhausted primary, one total refresh deadline.
        async with self.slots:
            if self.router is None:
                return await attempt(request)
            return await self.router.awrap_model_call(request, attempt)


def is_timeout(error: Exception) -> bool:
    # Providers may wrap the native timeout in a model or transport error.
    cause: BaseException | None = error
    for _ in range(6):
        if isinstance(cause, (TimeoutError, httpx.TimeoutException, openai.APITimeoutError, anthropic.APITimeoutError)):
            return True
        if cause is None:
            break
        cause = cause.__cause__
    return False
