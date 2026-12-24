"""Replay content-free shadow observations in prediction-time order."""

import heapq
import json
import math
from collections import Counter, defaultdict
from datetime import datetime
from statistics import median
from typing import Any

from .calibration import MIN_SAMPLE_TOKENS, WINDOW_SIZE, build_profile, profile_key

REPORT_VERSION = 1
MIN_HOLDOUT = 20
MIN_NEAR_LIMIT = 5
_SHADOW = "TOKEN_USAGE_SHADOW "
_WRITE = "TOKEN_CALIBRATION_WRITE "


def _number(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _time(value: Any) -> datetime | None:
    try:
        timestamp = datetime.fromisoformat(value)
        return timestamp if timestamp.tzinfo else None
    except (TypeError, ValueError):
        return None


def nearest_rank(values: list[float], percentile: float) -> float | None:
    return sorted(values)[math.ceil(percentile * len(values)) - 1] if values else None


def _metrics(pairs: list[tuple[int, int]]) -> dict:
    return {
        "samples": len(pairs),
        "median_absolute_relative_error": median(abs(p - a) / a for p, a in pairs)
        if pairs
        else None,
        "p95_underestimate": nearest_rank([max(0.0, (a - p) / a) for p, a in pairs], 0.95),
    }


def _identity(record: dict) -> tuple[str, ...] | None:
    estimate = record.get("estimate")
    key = estimate.get("calibration_key") if isinstance(estimate, dict) else None
    if (
        isinstance(key, (tuple, list))
        and len(key) == 6
        and all(isinstance(v, str) and v for v in key)
        and key[0] == record.get("gateway_id")
        and key[1] == record.get("endpoint_type")
    ):
        return tuple(key)
    return None


def _estimate_pairs(rows: list[dict]) -> dict:
    return {
        name: _metrics([(row[name], row["actual"]) for row in rows if row[name] is not None])
        for name in ("legacy", "raw", "center", "conservative", "replayed_center")
    }


def _emergency(preflight: dict, limit: int) -> tuple[bool, bool] | None:
    threshold = preflight.get("emergency_threshold")
    old_history = _number(preflight.get("history_tokens"))
    old_budget = _number(preflight.get("history_budget"))
    estimate = preflight.get("estimate")
    if not (
        isinstance(threshold, (int, float))
        and 0 < threshold <= 1
        and old_history is not None
        and old_budget is not None
        and isinstance(estimate, dict)
    ):
        return None
    components = estimate.get("component_tokens")
    raw = _number(estimate.get("raw_tokens"))
    center = _number(estimate.get("calibrated_tokens"))
    if not (isinstance(components, dict) and raw and center):
        return None
    costs = [_number(components.get(name)) for name in ("system", "tools", "schema")]
    if any(cost is None for cost in costs):
        return None
    fixed = math.ceil(min(raw, sum(costs)) * center / raw)
    fixed = min(fixed, center)
    new_budget = max(0, limit - fixed)
    return (
        old_budget == 0 or old_history >= threshold * old_budget,
        new_budget == 0 or center - fixed >= threshold * new_budget,
    )


def _summarize(identity: tuple[str, ...], samples: list[dict], timings: dict[str, float]) -> dict:
    # Insert a sample into the replay window only once its completion predates
    # a later request's send time. Simultaneous completions remain excluded.
    windows = []
    pending = []
    matched = []
    skips = Counter()
    preflight_changed = 0
    overflow = 0
    elapsed = []
    writes = []
    emergency = Counter()
    for record in sorted(samples, key=lambda s: (_time(s["started_at"]), s["attempt_id"])):
        started = _time(record["started_at"])
        while pending and pending[0][0] < started:
            windows.append(heapq.heappop(pending))
        windows = windows[-WINDOW_SIZE:]
        estimate = record["estimate"]
        usage = record.get("usage") or {}
        actual = _number(usage.get("input_tokens")) if isinstance(usage, dict) else None
        raw = _number(estimate.get("raw_tokens"))
        completed = _time(record.get("completed_at"))
        overflow += (
            record.get("skip_reason") == "context_overflow"
            or record.get("provider_overflow") is True
        )
        if (
            isinstance(ms := record.get("estimation_ms"), (float, int))
            and math.isfinite(ms)
            and ms >= 0
        ):
            elapsed.append(float(ms))
        if (ms := timings.get(record["attempt_id"])) is not None:
            writes.append(ms)
        if not (
            record.get("eligible") is True
            and estimate.get("coverage") == "complete"
            and actual
            and raw
            and completed
            and completed >= started
        ):
            reason = record.get("skip_reason")
            skips[reason if isinstance(reason, str) and reason else "incomplete_pair"] += 1
            continue
        replay = build_profile("", [(x[2], x[3]) for x in reversed(windows)])
        version = _number(estimate.get("profile_version")) or 0
        if record.get("calibration_eligible") is True and raw >= MIN_SAMPLE_TOKENS:
            heapq.heappush(pending, (completed, record["attempt_id"], raw, actual))
        preflight = record.get("preflight") or {}
        comparable = (
            isinstance(preflight, dict)
            and record.get("preflight_matches") is True
            and preflight.get("compacted") is False
        )
        if preflight and not comparable:
            preflight_changed += 1
        limit = _number(preflight.get("input_limit")) if comparable else None
        if (
            limit
            and preflight.get("counter", "legacy") == "legacy"
            and (forced := _emergency(preflight, limit))
        ):
            old, new = forced
            emergency["samples"] += 1
            emergency["legacy_forced"] += old
            emergency["new_forced"] += new
            emergency["new_only"] += new and not old
            emergency["legacy_only"] += old and not new
        legacy = _number(record.get("calibrated_tokens"))
        center = _number(estimate.get("calibrated_tokens"))
        conservative = _number(estimate.get("conservative_tokens"))
        matched.append(
            {
                "actual": actual,
                "legacy": legacy,
                "raw": raw,
                "center": center,
                "conservative": conservative,
                "replayed_center": replay.center(raw),
                "limit": limit,
                "usable": (
                    replay.sample_count == WINDOW_SIZE
                    and estimate.get("sample_count") == WINDOW_SIZE
                    and version > 0
                    and record.get("compaction_counter", "legacy") == "legacy"
                    and legacy is not None
                    and center is not None
                    and record.get("calibration_eligible") is True
                    and raw >= MIN_SAMPLE_TOKENS
                    and record.get("call_kind") == "agent"
                    and estimate.get("confidence") == "medium"
                    and not estimate.get("fallback_reason")
                ),
                "stage": "cold"
                if estimate.get("sample_count", 0) in range(5)
                else "warm"
                if estimate.get("sample_count", 0) in range(5, 20)
                else "stable",
                "length": "near_limit"
                if limit and actual >= 0.8 * limit
                else "long"
                if actual >= 32000
                else "short",
            }
        )

    holdout = [row for row in matched if row["usable"]]
    near = [row for row in holdout if row["length"] == "near_limit"]
    metrics = _estimate_pairs(holdout)
    legacy, center = metrics["legacy"], metrics["center"]
    fields = ("median_absolute_relative_error", "p95_underestimate")
    no_regression = bool(holdout) and all(center[k] <= legacy[k] for k in fields)
    improved = no_regression and any(center[k] < legacy[k] for k in fields)
    boundaries = {}
    for kind in ("legacy", "center", "conservative"):
        comparable = [row for row in holdout if row["limit"] and row[kind] is not None]
        boundaries[kind] = {
            "samples": len(comparable),
            "missed_limit": sum(row[kind] < row["limit"] <= row["actual"] for row in comparable),
            "early_limit": sum(row["actual"] < row["limit"] <= row[kind] for row in comparable),
        }
    boundary_regression = any(
        boundaries["center"][key] > boundaries["legacy"][key]
        for key in ("missed_limit", "early_limit")
    )
    reasons = []
    if len(holdout) < MIN_HOLDOUT:
        reasons.append("insufficient_holdout")
    if len(near) < MIN_NEAR_LIMIT:
        reasons.append("insufficient_comparable_near_limit")
    if not improved:
        reasons.append("accuracy_gate")
    if boundary_regression or overflow:
        reasons.append("context_limit_regression_or_overflow")
    return {
        "identity": identity,
        "attempts": len(samples),
        "paired": len(matched),
        "pair_rate": len(matched) / len(samples),
        "holdout": len(holdout),
        "near_limit": len(near),
        "skips": dict(skips),
        "preflight_changed_or_compacted": preflight_changed,
        "provider_overflows": overflow,
        "all_pairs": _estimate_pairs(matched),
        "holdout_metrics": metrics,
        "groups": {
            f"{stage}/{size}": _estimate_pairs(group)
            for stage in ("cold", "warm", "stable")
            for size in ("short", "long", "near_limit")
            if (
                group := [row for row in matched if row["stage"] == stage and row["length"] == size]
            )
        },
        "limit_checks": boundaries,
        "shadow_emergency_thresholds": dict(emergency),
        "estimation_p95_ms": nearest_rank(elapsed, 0.95),
        "database_p95_ms": nearest_rank(writes, 0.95),
        "blocked_by": reasons,
    }


def replay(lines, *, real_samples: bool = False, route_filter: set[str] | None = None) -> dict:
    """A diagnostic replay can never produce an activation report."""
    by_attempt = {}
    writes = {}
    invalid = duplicates = 0
    conflicts = set()
    for line in lines:
        _, marker, data = line.partition(_SHADOW)
        if not marker:
            _, marker, data = line.partition(_WRITE)
        if not marker:
            continue
        try:
            record = json.loads(data)
        except ValueError:
            invalid += 1
            continue
        if (
            not isinstance(record, dict)
            or not isinstance(attempt := record.get("attempt_id"), str)
            or not attempt
        ):
            invalid += 1
            continue
        if marker == _WRITE:
            ms = record.get("duration_ms")
            if isinstance(ms, (int, float)) and math.isfinite(ms) and ms >= 0:
                writes[attempt] = float(ms)
            continue
        if attempt in by_attempt:
            duplicates += 1
            if by_attempt[attempt] != record:
                conflicts.add(attempt)
        else:
            by_attempt[attempt] = record
    routes = defaultdict(list)
    for attempt, record in by_attempt.items():
        if (identity := _identity(record)) and _time(record.get("started_at")):
            routes[identity].append(record)
        else:
            invalid += 1
    summaries = {
        profile_key(identity): _summarize(identity, values, writes)
        for identity, values in sorted(routes.items())
    }
    return {
        "report_version": REPORT_VERSION,
        "source": "real_worker" if real_samples else "diagnostic",
        "attempts": len(by_attempt),
        "duplicates": duplicates,
        "conflicting_attempts": len(conflicts),
        "unusable_records": invalid,
        "routes": summaries,
        "eligible_routes": [
            key
            for key, row in summaries.items()
            if real_samples
            and not conflicts
            and not row["blocked_by"]
            and (route_filter is None or key in route_filter)
        ],
    }
