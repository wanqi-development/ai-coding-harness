"""PR and review data shared within one logical turn."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class PrReviewTarget:
    pull_request_id: int
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    snapshot_dir: str


@dataclass(slots=True)
class PrState:
    number: int | None = None
    refs: dict[str, str] | None = None
    review_id: int | None = None
    review_payload: dict[str, Any] | None = None
    review_targets: dict[int, PrReviewTarget] = field(default_factory=dict)
    review_snapshot_dirs: set[str] = field(default_factory=set)
    review_lock: asyncio.Lock = field(default_factory=asyncio.Lock, compare=False)

    def checkpoint(self) -> dict[str, Any]:
        return {
            "pr": self.number,
            "review_snapshot_dirs": sorted(self.review_snapshot_dirs),
            "review_targets": {str(k): asdict(v) for k, v in self.review_targets.items()},
        }

    @classmethod
    def restore(cls, saved: dict[str, Any], refs: dict[str, str] | None) -> PrState:
        runtime = saved.get("runtime_state", {})
        return cls(
            number=saved.get("pr"),
            refs=dict(refs) if refs is not None else None,
            review_id=runtime.get("review_id"),
            review_payload=runtime.get("review_payload"),
            review_snapshot_dirs=set(saved.get("review_snapshot_dirs", ())),
            review_targets={int(k): PrReviewTarget(**v) for k, v in saved.get("review_targets", {}).items()},
        )
