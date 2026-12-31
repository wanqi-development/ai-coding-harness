"""Reproduce a first-use generation longer than the former chat deadline."""

import asyncio
import os

import pytest

from tests.memory_generation import publications
from tests.test_manual_memory import refresh, unbound
from tests.test_memory_initialization import env, reply, response  # noqa: F401
from tests.test_memory_refresh import repo, state, text  # noqa: F401


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy", "current"])
async def test_first_publication_crosses_chat_deadline(repo, monkeypatch, legacy):  # noqa: F811
    """Replay the old *total* limit independently of the SDK timeout, using the same real Git tree."""
    assert repo.settings.model_primary_timeout_seconds == 120
    assert repo.settings.memory_initial_timeout_seconds == repo.settings.memory_model_timeout_seconds == 300
    if legacy:
        repo.settings.memory_initial_timeout_seconds = repo.settings.model_primary_timeout_seconds

    loop = asyncio.get_running_loop()
    clock = loop.time
    cancelled = False
    realtime = os.environ.get("HARNESS_MEMORY_REALTIME") == "1"

    async def slow_model(*args, **kwargs):
        nonlocal cancelled
        try:
            if realtime:
                await asyncio.sleep(125)
            else:
                # Advance only this test's event loop, after the database claim and fetch have completed.
                monkeypatch.setattr(loop, "time", lambda: clock() + 125)
                await asyncio.sleep(0.01)
            return reply(response())
        except asyncio.CancelledError:
            cancelled = True
            raise

    repo.model.ainvoke.side_effect = slow_model
    turn = unbound(repo)
    result = await refresh(repo, turn)
    row = await state(repo)
    assert row.claim_expires_at is None
    assert cancelled == legacy
    assert repo.settings.model_primary_timeout_seconds == 120
    if legacy:
        assert not result["ok"] and result["details"]["timed_out"]
        assert result["details"]["stage"] == "generate" and result["details"]["target_sha"] == repo.old
        assert row.status == "failed" and row.commit_sha is None
        assert await text(repo) is None and not publications(turn)
        assert (await refresh(repo, turn))["details"]["reused"]
    else:
        assert result["ok"] and result["mode"] == "initial" and result["updated"]
        assert row.status == "ready" and row.commit_sha == result["commit_sha"] == repo.old
        assert "Python" in await text(repo)
        assert [event["repository_id"] for event in publications(turn)] == [repo.rid]
        assert (await refresh(repo, turn))["reused"]
        assert not publications(turn)
    repo.model.ainvoke.assert_awaited_once()
