"""Multi Worker deployment configuration."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.agent.tokens.persistence import current_calibration
from ai_coding_harness.config import Settings
from ai_coding_harness.server import multi_runtime
from ai_coding_harness.server import runtime as runtime_module
from ai_coding_harness.server.gateway_runs import GatewayRunHub
from ai_coding_harness.server.worker_runs import WorkerRunHub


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


@pytest.mark.parametrize(("open_mode", "hub_type"), [
    (multi_runtime.open_http_runtime, GatewayRunHub),
    (multi_runtime.open_worker_runtime, WorkerRunHub),
])
async def test_runtime_builds_the_hub_for_its_role(monkeypatch, open_mode, hub_type):
    redis = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(multi_runtime, "build_redis", AsyncMock(return_value=redis))

    @asynccontextmanager
    async def open_runtime(settings, *, make_runs, **kwargs):
        database = SimpleNamespace()
        yield SimpleNamespace(database=database, runs=make_runs(SimpleNamespace(), database))

    @asynccontextmanager
    async def delivery_loop(database, runs):
        yield

    monkeypatch.setattr(multi_runtime, "open_runtime", open_runtime)
    monkeypatch.setattr(multi_runtime, "delivery_loop", delivery_loop)
    settings = Settings(
        _env_file=None, redis_url="redis://127.0.0.1:6379/0", session_cache_encryption_key="a1" * 32,
    )
    async with open_mode(settings) as runtime:
        assert type(runtime.runs) is hub_type
    redis.aclose.assert_awaited_once()


@pytest.mark.parametrize(("mode", "is_worker", "enabled"), [
    ("shadow", True, True),
    ("legacy", True, False),
    ("shadow", False, False),
])
async def test_shadow_calibration_lives_until_worker_runs_shutdown(monkeypatch, mode, is_worker, enabled):
    database = SimpleNamespace(prepare=AsyncMock(), dispose=AsyncMock())
    manager = SimpleNamespace(close_local_runtimes=AsyncMock())
    monkeypatch.setattr(runtime_module, "Database", lambda _: database)
    monkeypatch.setattr(runtime_module, "SessionManager", lambda **_: manager)
    for name in ("HarnessService", "AuthService", "UserAdminService"):
        monkeypatch.setattr(runtime_module, name, lambda **_: SimpleNamespace())
    for name in ("setup_logging", "setup_tracing", "build_web_search_tool"):
        monkeypatch.setattr(runtime_module, name, lambda *_args, **_kwargs: None)
    for name in ("build_store", "build_checkpointer", "close_persistence", "refresh_models"):
        monkeypatch.setattr(runtime_module, name, AsyncMock())

    async def shutdown():
        assert (current_calibration.get() is not None) is enabled

    hub = WorkerRunHub(SimpleNamespace(), buffer=None, lock=None) if is_worker else SimpleNamespace()
    if is_worker:
        monkeypatch.setattr(hub, "shutdown", AsyncMock(side_effect=shutdown))
    settings = Settings(_env_file=None, token_estimation_mode=mode)
    async with runtime_module.open_runtime(
        settings, make_runs=lambda *_: hub, session_cache=SimpleNamespace()
    ):
        assert (current_calibration.get() is not None) is enabled
    assert current_calibration.get() is None
    database.dispose.assert_awaited_once()
    if is_worker:
        hub.shutdown.assert_awaited_once()
