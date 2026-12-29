"""Repository refresh outcomes for a logical turn. Never cache the documents here."""

import asyncio
import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

_MANUAL_REQUEST = re.compile(
    r"(?:PR(?:#?\d+)?(?:已经|已)?合并了?[,，。]?)?"
    r"(?:请|我想|麻烦)?(?:帮我)?(?:手动|强制|全量|重新){0,2}(?:刷新|更新|重建|初始化)(?:一下|下)?"
    r"(?:(?P<name>[\w.-]+/[\w.-]+?)的?|当前|这个|该)?仓库的?记忆(?:吧|一下)?[，,。！!]*",
    re.IGNORECASE,
)


def manual_memory_target(message, bindings) -> int | None:
    """Reserve only unambiguous direct requests. The tool still decides how to refresh."""
    if len(message) > 512:
        return None
    match = _MANUAL_REQUEST.fullmatch("".join(message.split()))
    if not match:
        return None
    name = match["name"]
    targets = {b.repository_id for b in bindings if not name or b.full_name.casefold() == name.casefold()}
    return next(iter(targets)) if len(targets) == 1 else None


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
    manual_target: int | None = None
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
