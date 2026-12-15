"""Multi Worker deployment configuration."""

import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.server import multi_runtime


def test_default_database_uses_postgres() -> None:
    assert Settings(_env_file=None).resolved_database_url.startswith("postgresql+psycopg://")


def test_multi_rejects_non_postgres_database() -> None:
    settings = Settings(_env_file=None, database_url="mysql+pymysql://localhost/test.db")
    with pytest.raises(ValueError, match="PostgreSQL"):
        settings.validate_deployment()


def test_multi_entrypoints_require_redis_even_with_legacy_inline_config(monkeypatch) -> None:
    monkeypatch.setenv("DEPLOYMENT_MODE", "standalone")
    monkeypatch.setenv("RUN_EXECUTION_MODE", "inline")
    monkeypatch.setenv("APP_ROLE", "all")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/harness")
    monkeypatch.setenv("REDIS_URL", "")
    with pytest.raises(ValueError, match="REDIS_URL"):
        multi_runtime.get_settings()
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    assert multi_runtime.get_settings().redis_required
