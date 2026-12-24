import json
from datetime import UTC, datetime, timedelta

from ai_coding_harness.agent.tokens.calibration import profile_key
from ai_coding_harness.agent.tokens.compaction import approved_routes
from ai_coding_harness.agent.tokens.replay import replay

_ID = ("gateway", "chat_completions", "model", "o200k_base", "v1", "serialized-fragments-v1")
_EPOCH = datetime(2026, 12, 20, tzinfo=UTC)


def sample(i, identity=_ID, **updates):
    row = {
        "attempt_id": f"{identity[0]}-{i}",
        "gateway_id": identity[0],
        "endpoint_type": identity[1],
        "started_at": (_EPOCH + timedelta(seconds=i * 2)).isoformat(),
        "completed_at": (_EPOCH + timedelta(seconds=i * 2 + 1)).isoformat(),
        "eligible": True,
        "calibration_eligible": True,
        "call_kind": "agent",
        "calibrated_tokens": 9000,
        "usage": {"input_tokens": 8500},
        "estimate": {
            "calibration_key": identity,
            "coverage": "complete",
            "confidence": "medium",
            "raw_tokens": 4000,
            "calibrated_tokens": 8500,
            "conservative_tokens": 8500,
            "sample_count": min(i, 50),
            "profile_version": i,
        },
        "preflight": {"compacted": False, "input_limit": 10000},
        "preflight_matches": True,
        "estimation_ms": 4.0,
    }
    row.update(updates)
    return row


def lines(rows):
    return ["worker | TOKEN_USAGE_SHADOW " + json.dumps(row) for row in rows]


def test_replay_statistics_and_report_activation(tmp_path):
    key = profile_key(_ID)
    rows = [sample(i) for i in range(75)]
    logs = lines(rows) + [
        'worker | TOKEN_CALIBRATION_WRITE {"attempt_id":"gateway-74","duration_ms":3}'
    ]
    report = replay(logs, real_samples=True)
    route = report["routes"][key]
    assert report["eligible_routes"] == [key]
    assert route["paired"] == 75 and route["holdout"] == route["near_limit"] == 25
    assert route["holdout_metrics"]["center"]["median_absolute_relative_error"] == 0
    assert route["holdout_metrics"]["legacy"]["median_absolute_relative_error"] > 0
    assert route["holdout_metrics"]["raw"]["p95_underestimate"] > 0.5
    assert route["holdout_metrics"]["replayed_center"]["median_absolute_relative_error"] == 0
    assert route["database_p95_ms"] == 3 and route["estimation_p95_ms"] == 4
    assert set(route["groups"]) == {"cold/near_limit", "warm/near_limit", "stable/near_limit"}
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    assert approved_routes(path) == frozenset([key])
    assert replay(logs)["eligible_routes"] == []
    assert replay(logs, real_samples=True, route_filter={"other"})["eligible_routes"] == []


def test_future_completions_cannot_qualify_holdout():
    rows = [
        sample(i, completed_at=(_EPOCH + timedelta(hours=1, seconds=i)).isoformat())
        for i in range(75)
    ]
    report = replay(lines(rows), real_samples=True)
    assert report["routes"][profile_key(_ID)]["holdout"] == 0
    assert report["eligible_routes"] == []


def test_compacted_or_different_requests_do_not_prove_near_limit():
    rows = [
        sample(
            i,
            preflight_matches=i % 2 == 0,
            preflight={"compacted": i % 2 == 0, "input_limit": 10000},
        )
        for i in range(75)
    ]
    report = replay(lines(rows), real_samples=True)
    route = report["routes"][profile_key(_ID)]
    assert route["paired"] == 75 and route["holdout"] == 25
    assert route["near_limit"] == 0 and route["preflight_changed_or_compacted"] == 75
    assert report["eligible_routes"] == []


def test_duplicate_attempts_are_deduplicated_and_conflicts_fail_closed():
    rows = [sample(i) for i in range(75)]
    repeated = replay(lines(rows + [rows[-1]]), real_samples=True)
    assert repeated["attempts"] == 75 and repeated["duplicates"] == 1
    assert repeated["eligible_routes"] == [profile_key(_ID)]
    altered = {**rows[-1], "usage": {"input_tokens": 5000}}
    conflicted = replay(lines(rows + [altered]), real_samples=True)
    assert conflicted["conflicting_attempts"] == 1
    assert conflicted["eligible_routes"] == []


def test_routes_and_versions_cannot_pool_samples():
    second = ("other", *_ID[1:])
    lines_a = lines(sample(i) for i in range(50))
    lines_b = lines(sample(i, second) for i in range(49))
    report = replay(lines_b + lines_a, real_samples=True)
    assert len(report["routes"]) == 2
    assert report["eligible_routes"] == []


def test_overflow_and_new_boundary_miss_block_release():
    rows = [sample(i) for i in range(75)]
    rows[-1]["usage"]["input_tokens"] = 10500
    rows[-1]["calibrated_tokens"] = 10800
    rows.append(sample(76, eligible=False, provider_overflow=True, usage=None))
    report = replay(lines(rows), real_samples=True)
    route = report["routes"][profile_key(_ID)]
    assert route["limit_checks"]["legacy"]["missed_limit"] == 0
    assert route["limit_checks"]["center"]["missed_limit"] == 1
    assert route["provider_overflows"] == 1
    assert report["eligible_routes"] == []


def test_empty_or_malformed_report_does_not_enable_any_route(tmp_path):
    assert replay(["worker | TOKEN_USAGE_SHADOW {bad"], real_samples=True)["eligible_routes"] == []
    path = tmp_path / "report.json"
    path.write_text('{"report_version": 1, "source": "real_worker", "eligible_routes": ["other"]}')
    assert approved_routes(path) == frozenset()


def test_replay_reports_emergency_threshold_changes_for_matching_requests():
    row = sample(0)
    row["preflight"].update(
        history_tokens=6500,
        history_budget=9000,
        emergency_threshold=0.85,
        estimate={
            "raw_tokens": 5000,
            "calibrated_tokens": 9200,
            "component_tokens": {"system": 500, "tools": 0, "schema": 0},
        },
    )
    changed = sample(1, preflight={**row["preflight"]}, preflight_matches=False)
    result = replay(lines([row, changed]))["routes"][profile_key(_ID)][
        "shadow_emergency_thresholds"
    ]
    assert result == {
        "samples": 1,
        "legacy_forced": 0,
        "new_forced": 1,
        "new_only": 1,
        "legacy_only": 0,
    }
