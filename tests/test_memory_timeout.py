"""Deadline and cancellation contracts, with a real claim and no external services."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.server import repository_memory
from ai_coding_harness.server.memory_timeout import RefreshBudget
from tests.memory_generation import publications
from tests.test_manual_memory import refresh, tools, unbound
from tests.test_memory_initialization import COMMIT, env  # noqa: F401
from tests.turn_context import tool_config


async def test_budget_uses_original_start_including_queue_and_preflight():
    settings = Settings(_env_file=None)
    assert settings.memory_branch_timeout_seconds == 15
    assert settings.memory_model_timeout_seconds == 300
    start = asyncio.get_running_loop().time() - 73
    for trigger, force, seconds in (
        ("initial", False, 300), ("branch", False, 120), ("manual", True, 600), ("manual", False, 180),
    ):
        budget = RefreshBudget(settings, trigger, force, start)
        async with budget.timer:
            assert budget.timer.when() == start + seconds
            assert budget.claim_expires_at == budget.start_utc + timedelta(seconds=seconds + 60)
            if trigger == "manual" and not force:
                budget.switch(settings.memory_rebuild_timeout_seconds)
                assert budget.timer.when() == start + 600
                assert budget.claim_expires_at == budget.start_utc + timedelta(seconds=660)
    expired = RefreshBudget(settings, "manual", False, start - 180)
    async with expired.timer:
        with pytest.raises(TimeoutError):
            expired.switch(600)


async def test_branch_timeout_is_separate_from_fetch(env, monkeypatch):  # noqa: F811
    async def wait(**kwargs):
        await asyncio.Event().wait()

    env.settings.memory_branch_timeout_seconds = 0.05
    remote = SimpleNamespace(get_branch=AsyncMock(side_effect=wait))
    monkeypatch.setattr(repository_memory, "_platform_client", lambda *_: remote)
    turn = unbound(env)
    error = await refresh(env, turn)
    assert error["details"]["timed_out"] and error["details"]["stage"] == "resolve_base"
    assert error["details"]["previous_available"] is False
    assert (await refresh(env, turn))["details"]["reused"]
    remote.get_branch.assert_awaited_once()
    env.service.workspaces.resolve_repository_base.assert_not_called()

    async def fetch(*args):
        await asyncio.sleep(0.1)
        return "main", COMMIT

    remote.get_branch.side_effect = None
    remote.get_branch.return_value = {"name": "main", "commit": {"sha": COMMIT}}
    env.service.workspaces.resolve_repository_base.side_effect = fetch
    env.settings.model_primary_timeout_seconds = 0.01
    assert (await refresh(env, unbound(env)))["updated"]


async def test_total_timeout_includes_repository_queue(env):  # noqa: F811
    turn = unbound(env)
    env.settings.memory_manual_timeout_seconds = 0.05
    async with turn.memory_refresh.lock(env.rid):
        error = await asyncio.wait_for(refresh(env, turn), 2)
    assert error["details"]["stage"] == "queue" and error["details"]["timed_out"]
    env.service.workspaces.resolve_repository_base.assert_not_called()


async def test_initial_index_wait_expires_without_starting_generation(env):  # noqa: F811
    turn = unbound(env)
    env.settings.memory_initial_timeout_seconds = 0.05
    async with turn.memory_refresh.lock(env.rid):
        result = await env.service.conversation_index(turn, env.db.binding_id, "qa")
    assert result.status == "unavailable"
    assert (await refresh(env, turn))["details"]["stage"] == "queue"
    env.model.ainvoke.assert_not_called()


async def test_user_cancellation_releases_claim_and_propagates(env):  # noqa: F811
    started = asyncio.Event()

    async def wait(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    env.model.ainvoke.side_effect = wait
    turn = unbound(env)
    worker = asyncio.create_task(refresh(env, turn))
    try:
        await asyncio.wait_for(started.wait(), 5)
        async with env.db.session() as db:
            row = await dao.get_memory_state(db, repository_id=env.rid)
            assert 350 < (row.claim_expires_at - datetime.now(UTC)).total_seconds() <= 360
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    async with env.db.session() as db:
        row = await dao.get_memory_state(db, repository_id=env.rid)
        assert row.status == "failed" and row.claim_expires_at is None
    assert not publications(turn)


async def test_model_native_timeout_keeps_verified_old_version(env):  # noqa: F811
    assert (await refresh(env, unbound(env)))["updated"]
    env.model.ainvoke.side_effect = httpx.ReadTimeout("private payload")
    turn = unbound(env)
    error = await refresh(env, turn, force_rebuild=True)
    assert error["details"]["stage"] == "generate" and error["details"]["target_sha"] == COMMIT
    assert error["details"]["timed_out"] and error["details"]["previous_available"] is True
    assert "旧版" in error["message"] and "private" not in str(error)
    assert not publications(turn)
    assert (await refresh(env, turn))["message"] == error["message"]
    env.model.ainvoke.side_effect = None
    assert (await refresh(env, unbound(env)))["mode"] == "unchanged"


async def test_auto_timeout_warns_on_old_read_and_does_not_retry(env, monkeypatch):  # noqa: F811
    assert (await refresh(env, unbound(env)))["updated"]
    remote = SimpleNamespace(get_branch=AsyncMock(side_effect=httpx.ReadTimeout("private payload")))
    monkeypatch.setattr(repository_memory, "_platform_client", lambda *_: remote)
    turn = unbound(env)
    assert await env.service.refresh_changed(env.session, env.runtime, "qa", turn=turn) == {env.rid: "unavailable"}
    reader = tools(env, turn.session, turn.runtime)["read_repo_memory"]
    body = await reader.ainvoke({"path": "index"}, config=tool_config(turn))
    assert all(word in body for word in ("超时", "旧版", "下一轮", "Python"))
    assert "private" not in body
    assert (await refresh(env, turn, force_rebuild=True))["details"]["reused"]
    remote.get_branch.assert_awaited_once()
