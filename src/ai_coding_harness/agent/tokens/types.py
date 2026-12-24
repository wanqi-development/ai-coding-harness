"""Inputs and numeric results shared by local token estimators."""

from dataclasses import dataclass
from typing import Literal

Confidence = Literal["low", "medium"]
Coverage = Literal["complete", "partial"]


@dataclass(frozen=True, slots=True)
class TokenRoute:
    gateway_id: str
    endpoint_type: str
    requested_model: str
    provider: str = ""


@dataclass(frozen=True, slots=True)
class TokenEstimate:
    raw_tokens: int
    calibrated_tokens: int
    conservative_tokens: int
    ratio: float
    margin: float
    sample_count: int
    confidence: Confidence
    tokenizer_id: str
    tokenizer_version: str
    counting_version: str
    coverage: Coverage
    fallback_reason: str | None
    model_family: str
    canonical_model: str
    calibration_key: tuple[str, ...]
    component_tokens: dict[str, int]
    profile_version: int = 0
