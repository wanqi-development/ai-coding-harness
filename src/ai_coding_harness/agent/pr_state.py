"""PR and review data shared within one logical turn."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from typing import Any

PrKey = tuple[int, int]  # repository_id, number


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
    review_targets: dict[PrKey, PrReviewTarget] = field(default_factory=dict)
    local_ranges: set[tuple[int, int, str, str]] = field(default_factory=set)
    reports: dict[PrKey, int] = field(default_factory=dict)
    deliveries: dict[PrKey, dict[str, Any]] = field(default_factory=dict)
    review_snapshot_dirs: set[str] = field(default_factory=set)
    review_lock: asyncio.Lock = field(default_factory=asyncio.Lock, compare=False)

    def checkpoint(self) -> dict[str, Any]:
        return {
            "pr": self.number,
            "review_snapshot_dirs": sorted(self.review_snapshot_dirs),
            "review_targets": [[*key, asdict(v)] for key, v in self.review_targets.items()],
            "local_ranges": [list(item) for item in sorted(self.local_ranges)],
            "reports": [[*key, v] for key, v in self.reports.items()],
            "deliveries": [[*key, v] for key, v in self.deliveries.items()],
        }

    @classmethod
    def restore(cls, saved: dict[str, Any], refs: dict[str, str] | None) -> PrState:
        runtime = saved.get("runtime_state", {})
        targets = saved.get("review_targets", [])
        # Number-only snapshots cannot prove repository identity.
        if isinstance(targets, dict):
            targets = []
        return cls(
            number=saved.get("pr"),
            refs=dict(refs) if refs is not None else None,
            review_id=runtime.get("review_id"),
            review_payload=runtime.get("review_payload"),
            review_snapshot_dirs=set(saved.get("review_snapshot_dirs", ())),
            review_targets={(rid, n): PrReviewTarget(**v) for rid, n, v in targets},
            local_ranges={tuple(item) for item in saved.get("local_ranges", [])},
            reports={(rid, n): v for rid, n, v in saved.get("reports", [])},
            deliveries={(rid, n): v for rid, n, v in saved.get("deliveries", [])},
        )
