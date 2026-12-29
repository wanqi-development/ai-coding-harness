"""Repository refresh outcomes for a logical turn. Never cache the documents here."""

import asyncio
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict


class RefreshAttempt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trigger: Literal["initial", "branch", "manual"]
    status: str
    mode: str = "none"
    stage: str = "access"
    base_ref: str | None = None
    target_sha: str | None = None
    version: int | None = None
    timed_out: bool = False
    updated: bool = False

    @property
    def failed(self) -> bool:
        return self.status not in {"ready", "idle"}

    @property
    def full(self) -> bool:
        return self.mode in {"initial", "forced", "rebuild"}


@dataclass(slots=True)
class TurnMemory:
    attempts: dict[int, RefreshAttempt] = field(default_factory=dict)
    _locks: dict[int, asyncio.Lock] = field(default_factory=dict)

    def lock(self, rid: int) -> asyncio.Lock:
        return self._locks.setdefault(rid, asyncio.Lock())

    def warning(self, rid: int) -> bool:
        attempt = self.attempts.get(rid)
        return attempt is not None and attempt.failed

    def unavailable(self, rid: int) -> None:
        self.attempts.setdefault(rid, RefreshAttempt(trigger="branch", status="unavailable"))
