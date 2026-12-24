"""Deterministic statistics for the latest valid samples of one token route."""

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from fractions import Fraction
from uuid import UUID

from .types import TokenEstimate

WINDOW_SIZE = 50
MIN_SAMPLE_TOKENS = 1000
COLD_MARGIN = 0.25


def profile_key(identity: tuple[str, ...]) -> str:
    return hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class CalibrationSample:
    attempt_id: UUID
    logical_call_id: UUID
    calibration_key: str
    route_identity: tuple[str, ...]
    requested_model: str
    resolved_model: str | None
    started_at: datetime
    completed_at: datetime
    legacy_raw_tokens: int
    legacy_calibrated_tokens: int
    estimated_tokens: int
    calibrated_tokens: int
    conservative_tokens: int
    profile_version: int
    ratio: float
    margin: float
    actual_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int | None
    usage_source: str | None
    eligible: bool
    skip_reason: str | None


@dataclass(frozen=True, slots=True)
class CalibrationProfile:
    key: str
    version: int
    sample_count: int
    estimated_sum: int
    actual_sum: int
    ratio: float
    p95: float
    margin: float

    def effective_ratio(self) -> Fraction:
        return (
            Fraction(self.actual_sum, self.estimated_sum) if self.sample_count >= 5 else Fraction(1)
        )

    def center(self, raw_tokens: int) -> int:
        return math.ceil(raw_tokens * self.effective_ratio())

    def estimate(self, original: TokenEstimate) -> TokenEstimate:
        ratio = self.effective_ratio()
        center = math.ceil(original.raw_tokens * ratio)
        conservative = math.ceil(original.raw_tokens * ratio * (1 + Fraction(str(self.margin))))
        return replace(
            original,
            calibrated_tokens=center,
            conservative_tokens=conservative,
            ratio=float(ratio),
            margin=self.margin,
            sample_count=self.sample_count,
            profile_version=self.version,
        )


def build_profile(
    key: str, samples: Sequence[tuple[int, int]], *, version: int = 0
) -> CalibrationProfile:
    """Use the first 50 valid pairs in newest-first order."""
    valid = [
        (estimated, actual)
        for estimated, actual in samples
        if estimated >= MIN_SAMPLE_TOKENS and actual > 0
    ][:WINDOW_SIZE]
    count = len(valid)
    estimated_sum = sum(estimated for estimated, _ in valid)
    actual_sum = sum(actual for _, actual in valid)
    ratio = actual_sum / estimated_sum if count else 1.0
    errors = sorted(
        max(0.0, (actual * estimated_sum - estimated * actual_sum) / (estimated * actual_sum))
        for estimated, actual in valid
    )
    p95 = errors[math.ceil(0.95 * count) - 1] if count else 0.0
    return CalibrationProfile(
        key,
        version,
        count,
        estimated_sum,
        actual_sum,
        ratio,
        p95,
        p95 if count >= 20 else COLD_MARGIN,
    )
