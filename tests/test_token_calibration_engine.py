from dataclasses import replace

import pytest

from ai_coding_harness.agent.tokens.calibration import build_profile, profile_key
from ai_coding_harness.agent.tokens.estimator import TokenEstimator
from ai_coding_harness.agent.tokens.registry import TokenizerRegistry
from ai_coding_harness.agent.tokens.types import TokenRoute


@pytest.fixture
def estimate(tmp_path):
    estimator = TokenEstimator(TokenizerRegistry(encoding_dir=tmp_path))
    return estimator.estimate_request(
        TokenRoute("gateway", "responses", "gpt-4o"),
        {"input": "hello world"},
    )


@pytest.mark.parametrize("count", [0, 4, 5, 19, 20, 49, 50, 51])
def test_window_and_warmup_boundaries(count, estimate):
    values = [(2000, 3000)] * count
    profile = build_profile("key", values, version=1)
    assert profile.sample_count == min(count, 50)
    prediction = profile.estimate(replace(estimate, raw_tokens=2000))
    assert prediction.ratio == (1.5 if count >= 5 else 1)
    assert prediction.calibrated_tokens == (3000 if count >= 5 else 2000)
    assert prediction.margin == (0.25 if count < 20 else 0)
    assert prediction.conservative_tokens == (2500 if count < 5 else 3750 if count < 20 else 3000)
    assert prediction.profile_version == 1


def test_size_weighted_ratio_before_and_after_warmup(estimate):
    pairs = [(1000, 2000), (9000, 9000)]
    profile = build_profile("key", pairs)
    assert profile.ratio == 1.1
    assert profile.estimate(estimate).ratio == 1
    warmed = build_profile("key", pairs * 3)
    assert warmed.estimate(replace(estimate, raw_tokens=20)).calibrated_tokens == 22


def test_p95_uses_nearest_rank_and_actual_ratios():
    samples = [(1000, 1000)] * 18 + [(1000, 4000)] * 2
    profile = build_profile("key", samples)
    assert profile.ratio == 1.3
    assert profile.p95 == pytest.approx(4 / 1.3 - 1)
    assert profile.margin == profile.p95
    samples[18] = (1000, 1000)
    assert build_profile("key", samples).p95 == 0


def test_valid_limit_keeps_newest_and_skips_invalid():
    samples = [(1000, 2000)] * 50
    samples.insert(5, (999, 200000))
    samples.insert(10, (1000, 0))
    samples.append((1000, 9000))
    profile = build_profile("key", samples)
    assert profile.sample_count == 50
    assert profile.estimated_sum == 50000
    assert profile.actual_sum == 100000


def test_profile_key_separates_route_and_version(estimate):
    original = estimate.calibration_key
    variants = [
        (*original[:i], value + "-next", *original[i + 1 :]) for i, value in enumerate(original)
    ]
    assert (
        len({profile_key(original), *(profile_key(key) for key in variants)}) == len(original) + 1
    )
