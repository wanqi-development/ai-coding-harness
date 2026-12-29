"""Deadlines for a synchronous refresh, including time spent waiting for a slot."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import anthropic
import httpx
import openai

from ai_coding_harness.config import Settings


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

    def __init__(self, client, timeout: float, slots: asyncio.Semaphore):
        self.client = client
        self.timeout = timeout
        self.slots = slots
        self.profile = getattr(client, "profile", None)
        self.max_tokens = getattr(client, "max_tokens", None)

    async def ainvoke(self, *args, **kwargs):
        async with self.slots, asyncio.timeout(self.timeout):
            return await self.client.ainvoke(*args, **kwargs)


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
