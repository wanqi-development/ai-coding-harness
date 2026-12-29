"""One operation pins its route, while primary health belongs to the user and endpoint."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.infra.circuit import MemoryCircuitStore
from ai_coding_harness.server.memory_draft import generate_documents
from ai_coding_harness.server.memory_requests import _tokens, input_limit
from ai_coding_harness.server.repository_memory import RepositoryMemoryService
from tests.test_manual_memory import refresh, unbound
from tests.test_memory_groups import group_docs, outline, prepare, snapshot
from tests.test_memory_initialization import env, reply  # noqa: F401
from tests.test_memory_refresh import EMPTY, initialize, repo, state, text  # noqa: F401


def client(name, invoke, window=128000):
    return SimpleNamespace(model_name=name, profile={"max_input_tokens": window}, ainvoke=AsyncMock(side_effect=invoke))


def factory(primary, backup, *, store=None, slots=None, timeout=5):
    service = RepositoryMemoryService(
        database=None, store=None, workspaces=None, settings_for=None, model_for=lambda *_: primary,
        fallback_for=lambda *_: backup, circuit_store=store or MemoryCircuitStore(),
    )
    settings = SimpleNamespace(
        memory_model_timeout_seconds=timeout, fallback_circuit_threshold=3, fallback_circuit_cooldown_seconds=60,
    )
    return lambda: service._refresh_model("qa", 7, settings, slots or asyncio.Semaphore(3))


async def test_overview_switches_once_and_all_writers_use_backup(repo):  # noqa: F811
    sha = prepare(repo)
    repo.model.model_name = "primary"
    repo.model._llm_type = "test"
    repo.model.ainvoke.side_effect = ConnectionError

    async def generate(messages, config):
        data = json.loads(messages[1].content)
        if "materials" in data:
            return reply(outline())
        return reply({"documents": group_docs(data["group"])})

    backup = client("backup", generate)
    repo.service.fallback_for = lambda *_: backup
    repo.service.circuit_store = MemoryCircuitStore()
    turn = unbound(repo)
    result = await refresh(repo, turn)
    assert result["ok"] and result["commit_sha"] == sha
    assert len(turn.events.drain()) == 1
    assert repo.model.ainvoke.await_count == 1 and backup.ainvoke.await_count == 4
    # The next refresh starts on primary and uses the same fallback policy for incremental work.
    backup.ainvoke.side_effect = None
    backup.ainvoke.return_value = reply(EMPTY)
    next_sha = repo.commit("print('new')")
    assert await repo.refresh() == {repo.rid: "ready"}
    assert (await state(repo)).commit_sha == next_sha
    assert repo.model.ainvoke.await_count == 2 and backup.ainvoke.await_count == 5
    assert json.loads(backup.ainvoke.await_args.args[0][1].content)["from"] == sha


async def test_failed_backup_drains_siblings_preserves_old_version_and_stops_turn(repo):  # noqa: F811
    await initialize(repo)
    old = await text(repo)
    prepare(repo)
    entered, cancelled = set(), set()
    ready = asyncio.Event()

    async def generate(messages, config):
        data = json.loads(messages[1].content)
        if "materials" in data:
            return reply(outline())
        group = data["group"]
        entered.add(group)
        if len(entered) == 3:
            ready.set()
        if group == "business":
            await ready.wait()
            raise ConnectionError
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.add(group)

    repo.model = client("primary", generate)
    backup = client("backup", ConnectionError)
    repo.service.model_for = lambda *_: repo.model
    repo.service.fallback_for = lambda *_: backup
    repo.service.circuit_store = MemoryCircuitStore()
    turn = unbound(repo)
    result = await asyncio.wait_for(refresh(repo, turn, force_rebuild=True), 15)
    assert result["details"]["stage"] == "groups" and result["details"]["previous_available"]
    assert cancelled == {"foundation", "engineering"}
    assert (await refresh(repo, turn))["details"]["reused"]
    assert not turn.events.drain() and await text(repo) == old
    row = await state(repo)
    assert row.commit_sha == repo.old and row.claim_expires_at is None
    assert backup.ainvoke.await_count == 1 and repo.model.ainvoke.await_count == 4


async def test_switch_precedes_backup_completion_and_keeps_inflight_results():
    entered, switched = asyncio.Event(), asyncio.Event()
    queued = asyncio.Event()
    slots = asyncio.Semaphore(3)

    async def primary(n):
        if n == 2:
            entered.set()
        await entered.wait()
        if n == 0:
            raise ConnectionError
        await switched.wait()
        if n == 1:
            return "original"
        await queued.wait()
        raise TimeoutError

    async def backup(n):
        if n == 0:
            switched.set()
            await queued.wait()
        if n == 3:
            queued.set()
        return n

    first, second = client("p", primary), client("b", backup)
    model = factory(first, second, slots=slots)()
    results = await asyncio.wait_for(asyncio.gather(*(model.ainvoke(i) for i in range(4))), 3)
    assert results == [0, "original", 2, 3]
    assert [call.args[0] for call in first.ainvoke.await_args_list] == [0, 1, 2]
    assert sorted(call.args[0] for call in second.ainvoke.await_args_list) == [0, 2, 3]


async def test_three_inflight_primary_failures_open_shared_circuit_despite_backup_success():
    ready = asyncio.Event()

    async def fail():
        if primary.ainvoke.await_count == 3:
            ready.set()
        await ready.wait()
        raise ConnectionError

    primary = client("p", fail)
    backup = client("b", lambda: "ok")
    new = factory(primary, backup)
    model = new()
    assert await asyncio.gather(*(model.ainvoke() for _ in range(3))) == ["ok"] * 3
    assert await new().ainvoke() == "ok"
    assert primary.ainvoke.await_count == 3 and backup.ainvoke.await_count == 4


async def test_request_awaiting_circuit_admission_rechecks_route_before_sending():
    admitted, switched = asyncio.Event(), asyncio.Event()

    class DelayedStore(MemoryCircuitStore):
        async def acquire(self, *args, **kwargs):
            decision = await super().acquire(*args, **kwargs)
            if not admitted.is_set():
                admitted.set()
                await switched.wait()
            return decision

    primary = client("p", ConnectionError)
    backup = client("b", switched.set)
    model = factory(primary, backup, store=DelayedStore())()
    await asyncio.wait_for(asyncio.gather(model.ainvoke(), model.ainvoke()), 3)
    assert primary.ainvoke.await_count == 1 and backup.ainvoke.await_count == 2


async def test_smaller_backup_budget_applies_before_first_request_including_output_reserve():
    async def generate(messages, config):
        assert _tokens(messages) <= 4500
        data = json.loads(messages[1].content)
        if "group" in data:
            return reply({"documents": group_docs(data["group"])})
        if "evidence" in messages[0].content:
            paths = {item["path"] for item in data["materials"]}
            return reply({"evidence": [{"summary": "证据", "source_paths": sorted(paths)}]})
        return reply(outline())

    primary = client("p", generate)
    backup = client("b", ConnectionError, window=7000)
    backup.max_tokens = 2500
    model = factory(primary, backup)()
    assert input_limit(model) == 4500
    assert len(await generate_documents(model, snapshot(5000), ())) == 7
    assert primary.ainvoke.await_count > 4 and not backup.ainvoke.await_count
    assert input_limit(factory(primary, None)()) == 48000
    assert input_limit(factory(backup, primary)()) == 4500


async def test_local_validation_failure_and_cancellation_never_fall_back():
    primary = client("p", ValueError)
    backup = client("b", ConnectionError)
    new = factory(primary, backup)
    for _ in range(3):
        with pytest.raises(ValueError):
            await new().ainvoke()
    primary.ainvoke.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await new().ainvoke()
    primary.ainvoke.side_effect = None
    primary.ainvoke.return_value = reply({"invalid": True})
    with pytest.raises(ValueError):
        await generate_documents(new(), snapshot(), ())
    assert not backup.ainvoke.await_count


async def test_per_attempt_timeout_can_switch_but_outer_deadline_stops_both():
    primary = client("p", asyncio.Event().wait)
    backup = client("b", lambda: "ok")
    assert await factory(primary, backup, timeout=0.02)().ainvoke() == "ok"
    backup.ainvoke.side_effect = asyncio.Event().wait
    primary.ainvoke.side_effect = ConnectionError
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await factory(primary, backup)().ainvoke()
    assert primary.ainvoke.await_count == backup.ainvoke.await_count == 2
