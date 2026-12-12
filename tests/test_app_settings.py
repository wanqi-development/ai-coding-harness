"""Startup configuration for context alerts and intent clarification."""

from pathlib import Path

import pytest
from ai_coding_harness.api.app import create_app
from ai_coding_harness.config import Settings

from ai_coding_harness.server.multi_runtime import open_http_runtime

_THRESHOLDS = {
    "CONTEXT_WARN_RATIO": ("context_warn_ratio", 0.6, 0.65),
    "CONTEXT_ALERT_RATIO": ("context_alert_ratio", 0.8, 0.85),
    "INTENT_CLARIFY_CONFIDENCE": ("intent_clarify_confidence", 0.55, 0.0),
}


def test_threshold_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in _THRESHOLDS:
        monkeypatch.delenv(variable, raising=False)
    settings = Settings(_env_file=None)
    for field, default, _ in _THRESHOLDS.values():
        assert getattr(settings, field) == default


def test_thresholds_are_loaded_from_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable in _THRESHOLDS:
        monkeypatch.delenv(variable, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "".join(f"{variable}={value}\n" for variable, (_, _, value) in _THRESHOLDS.items()),
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    for field, _, value in _THRESHOLDS.values():
        assert getattr(settings, field) == value


def test_thresholds_are_loaded_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable, (_, _, value) in _THRESHOLDS.items():
        monkeypatch.setenv(variable, str(value))
    settings = Settings(_env_file=None)
    for field, _, value in _THRESHOLDS.values():
        assert getattr(settings, field) == value


def test_dynamic_settings_endpoint_is_absent() -> None:
    app = create_app(Settings(_env_file=None), open_http_runtime)
    assert "/app-settings" not in app.openapi()["paths"]
