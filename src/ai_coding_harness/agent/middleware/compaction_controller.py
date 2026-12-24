"""Automatic turn-start, subagent model-boundary and overflow compaction policy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CompactionPolicy:
    usage_threshold: float = 0.70
    min_reclaimable_tokens: int = 4_000
    emergency_enabled: bool = True
    emergency_threshold: float = 0.85
    summary_tokens: int = 3_000
    output_reserve: int = 4_096
    safety_margin: int = 1_024

    def __post_init__(self) -> None:
        if not 0 < self.usage_threshold <= self.emergency_threshold <= 1:
            raise ValueError("Compaction thresholds must satisfy 0 < usage <= emergency <= 1")
        if min(self.min_reclaimable_tokens, self.summary_tokens, self.output_reserve, self.safety_margin) < 0:
            raise ValueError("Compaction token budgets must be nonnegative")


class ContextCompactionController:
    def __init__(self, policy: CompactionPolicy) -> None:
        self.policy = policy

    def decide(
        self,
        snapshot: dict[str, Any],
        *,
        turn_start: bool,
        batch_complete: bool,
        force_reason: str | None = None,
        model_boundary: bool = False,
    ) -> dict[str, Any]:
        policy = self.policy
        usage = snapshot.get("usage_ratio", 0.0)
        verified = batch_complete and snapshot.get("candidate_cutoff", 0) > 0
        candidate_tokens = snapshot.get("candidate_tokens", 0) if verified else 0
        reclaimable = max(0, candidate_tokens - policy.summary_tokens)
        decision, trigger = "deferred", "model_call" if model_boundary else "turn_start"
        if not force_reason and snapshot.get("budget") == 0:
            force_reason = "no_input_budget"
        if not force_reason and usage >= 1:
            force_reason = "input_budget_exceeded"
        if force_reason or (
            not model_boundary and policy.emergency_enabled and usage >= policy.emergency_threshold
        ):
            decision, trigger, reason = "forced", "emergency", force_reason or "emergency_threshold"
        elif not (turn_start or model_boundary):
            reason = "not_turn_start"
        elif not batch_complete:
            reason = "incomplete_tool_batch"
        elif usage < policy.usage_threshold:
            reason = "below_usage_threshold"
        elif not verified:
            reason = "invalid_candidate_range"
        elif reclaimable < policy.min_reclaimable_tokens:
            reason = "below_min_reclaimable_tokens"
        else:
            decision, reason = "approved", "all_conditions_satisfied"
        return {
            "decision": decision,
            "trigger": trigger,
            "usage_ratio": usage,
            "verified_candidate_tokens": candidate_tokens,
            "reclaimable_tokens": reclaimable,
            "reason": reason,
        }
