"""Per-agent policy for requesting a compacted conversation history."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field


class CompactionRequest(BaseModel):
    estimated_redundancy_ratio: float = Field(
        ge=0,
        le=1,
        description="Estimated fraction of the current history that can be summarized, from 0 to 1.",
    )
    candidate_message_ids: list[str] = Field(
        default_factory=list,
        max_length=2,
        description=(
            "Copy the two candidate message references offered by the system in order: "
            "the first and last messages of the historical prefix, both inclusive. "
            "Leave empty when no candidate range was offered."
        ),
    )
    confidence: Literal["low", "medium", "high"] = Field(
        description="Confidence that the selected history can be summarized without losing active work."
    )
    reason: list[str] = Field(
        default_factory=list,
        description="Brief reasons the selected history can be summarized at this point.",
    )
    phase_boundary: bool = Field(
        default=False,
        description="Whether the agent is between task phases or has just completed a task.",
    )


@dataclass(frozen=True)
class CompactionPolicy:
    usage_threshold: float = 0.70
    redundancy_threshold: float = 0.30
    min_reclaimable_tokens: int = 4_000
    emergency_enabled: bool = True
    emergency_threshold: float = 0.90
    min_new_tokens: int = 10_000
    min_calls: int = 2
    summary_tokens: int = 20_000
    output_reserve: int = 4_096
    safety_margin: int = 1_024

    def __post_init__(self) -> None:
        if not 0 < self.usage_threshold <= self.emergency_threshold <= 1:
            raise ValueError("Compaction thresholds must satisfy 0 < usage <= emergency <= 1")
        if not 0 <= self.redundancy_threshold <= 1:
            raise ValueError("Compaction redundancy threshold must be between 0 and 1")
        if (
            min(
                self.min_reclaimable_tokens,
                self.min_new_tokens,
                self.min_calls,
                self.summary_tokens,
                self.output_reserve,
                self.safety_margin,
            )
            < 0
        ):
            raise ValueError("Compaction token budgets and call counts must be nonnegative")


class ContextCompactionController:
    def __init__(self, policy: CompactionPolicy) -> None:
        self.policy = policy

    def decide(
        self,
        snapshot: dict[str, Any],
        candidate_ids: list[str],
        *,
        force_reason: str | None = None,
    ) -> dict[str, Any]:
        policy = self.policy
        usage = snapshot.get("usage_ratio", 0.0)
        verified = bool(candidate_ids) and candidate_ids == snapshot.get("candidate_ids")
        candidate_tokens = snapshot.get("candidate_tokens", 0) if verified else 0
        redundancy = candidate_tokens / max(1, snapshot.get("history_tokens", 0))
        reclaimable = max(0, candidate_tokens - policy.summary_tokens)
        decision, trigger = "deferred", "agent_requested"
        if force_reason or (policy.emergency_enabled and usage >= policy.emergency_threshold):
            decision, trigger, reason = "forced", "emergency", force_reason or "emergency_threshold"
        elif usage < policy.usage_threshold:
            reason = "below_usage_threshold"
        elif not verified:
            reason = "invalid_candidate_range"
        elif redundancy < policy.redundancy_threshold:
            reason = "below_redundancy_threshold"
        elif reclaimable < policy.min_reclaimable_tokens:
            reason = "below_min_reclaimable_tokens"
        elif snapshot.get("cooldown"):
            reason = "cooldown"
        else:
            decision, reason = "approved", "all_conditions_satisfied"
        return {
            "decision": decision,
            "trigger": trigger,
            "usage_ratio": usage,
            "redundancy_ratio": redundancy,
            "verified_candidate_tokens": candidate_tokens,
            "reclaimable_tokens": reclaimable,
            "reason": reason,
        }
