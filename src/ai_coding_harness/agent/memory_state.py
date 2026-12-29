"""Repository refresh outcomes for a logical turn. Never cache the documents here."""

import asyncio
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class RefreshAttempt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trigger: Literal["initial", "branch", "manual"]
    status: Literal[
        "ready", "idle", "busy", "unavailable", "conflict", "cancelled",
        "empty", "initializing", "refreshing", "stale",
    ]
    mode: Literal[
        "none", "initial", "forced", "rebuild", "incremental", "unchanged", "recovery", "cached",
    ] = "none"
    stage: Literal[
        "access", "queue", "resolve_base", "read_index", "receipt", "claim", "fetch", "ancestry",
        "revise", "snapshot", "generate", "render", "publish", "acknowledge",
    ] = "access"
    base_ref: str | None = None
    target_sha: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    version: int | None = None
    timed_out: bool = False
    updated: bool = False
    previous_available: bool | None = None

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

    def checkpoint(self) -> dict[str, dict]:
        return {str(rid): attempt.model_dump(mode="json") for rid, attempt in self.attempts.items()}

    def restore(self, saved, repository_ids: set[int]) -> None:
        if not isinstance(saved, dict):
            return
        for rid in repository_ids:
            if str(rid) not in saved:
                continue
            try:
                self.attempts[rid] = RefreshAttempt.model_validate(saved[str(rid)], strict=True)
            except ValidationError:
                # An unreadable attempt must not enable another generation in this turn.
                self.unavailable(rid)
