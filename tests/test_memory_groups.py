"""Controlled model calls over real Git snapshots and a temporary PostgreSQL claim."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.agent.memory_state import TurnMemory
from ai_coding_harness.server import repository_memory
from ai_coding_harness.server.memory_draft import generate_documents
from ai_coding_harness.server.memory_requests import _tokens, input_limit
from ai_coding_harness.server.memory_snapshot import MemorySnapshot
from ai_coding_harness.server.memory_timeout import MemoryModel
from tests.test_manual_memory import refresh, unbound
from tests.test_memory_initialization import COMMIT, env, reply, response  # noqa: F401
from tests.test_memory_refresh import initialize, repo, state, text  # noqa: F401


def outline():
    return {
        "modules": [{"slug": "entry", "summary": "入口", "source_paths": ["app.py"]}],
        "domains": [{"slug": "users", "summary": "登录", "source_paths": ["users.py"]}],
        "engineering": [{"summary": "测试", "source_paths": ["tests.py"]}],
    }


def group_response(name):
    data = response()
    docs = data.pop("documents")
    if name == "foundation":
        return data
    if name == "business":
        return {"documents": [{**doc, "source_paths": ["users.py"]} for doc in docs]}
    assert name == "engineering"
    return {"documents": [{"kind": "operation", "slug": "test", "content": "测试入口", "source_paths": ["tests.py"]}]}


def snapshot(size=4):
    files = {"app.py": "a" * size, "users.py": "中文" * size, "tests.py": "test" * size}
    files.update({f"file{i}.py": "note" for i in range(6)})
    return MemorySnapshot(COMMIT, tuple(files), files)


def prepare(fixture):
    for path, data in snapshot().excerpts.items():
        (fixture.root / path).write_text(data, encoding="utf-8")
    return fixture.commit("print('entry')")


@pytest.mark.parametrize("extras", [False, True])
async def test_grouped_full_refresh_publishes_once_after_all_writers(repo, extras):  # noqa: F811
    sha = prepare(repo)
    entered = set()
    ready = asyncio.Event()
    delivered = set()

    async def generate(messages, config):
        data = json.loads(messages[1].content)
        assert data["commit"] == sha and config == {"callbacks": []}
        if "materials" in data:
            plan = outline()
            if extras:
                plan["engineering"][0]["slug"] = "unexpected-engineering-id"
                plan["modules"][0]["notes"] = "unused"
                plan["domains"][0]["aliases"] = ["unused"]
                plan["metadata"] = {"unused": True}
            return reply(plan)
        assert data["overview"] == outline()
        assert delivered.isdisjoint(data["excerpts"])
        delivered.update(data["excerpts"])
        entered.add(data["group"])
        if len(entered) == 3:
            ready.set()
        await asyncio.wait_for(ready.wait(), 3)
        assert await text(repo) is None
        result = group_response(data["group"])
        if data["group"] == "foundation":
            assert '"overview":{' in messages[0].content and '"modules":{' in messages[0].content
            if extras:
                result["overview"].update(kind="feature", slug="modules")
                result["modules"].update(kind="directory", slug="../outside")
                result = dict(reversed(result.items()))
        return reply(result)

    repo.model.ainvoke.side_effect = generate
    turn = unbound(repo)
    result = await refresh(repo, turn)
    assert result["updated"] and result["commit_sha"] == sha
    assert entered == {"foundation", "business", "engineering"}
    assert delivered == {"app.py", "users.py", "tests.py"}
    assert "Python" in await text(repo)
    assert "框架调用模块" in await text(repo, "architecture/overview.md")
    assert "示例" in await text(repo, "architecture/modules.md")
    assert "app.py 是启动入口" in await text(repo, "architecture/directory.md")
    assert "login.md" in await text(repo, "domains/users.md")
    assert repo.model.ainvoke.await_count == 4 and len(turn.events.drain()) == 1
    assert (await state(repo)).claim_expires_at is None


async def test_invalid_group_cancels_and_drains_siblings_before_releasing_claim(repo, caplog):  # noqa: F811
    await initialize(repo)
    old = await text(repo)
    prepare(repo)
    entered, cancelled = set(), set()
    ready = asyncio.Event()

    async def generate(messages, config):
        data = json.loads(messages[1].content)
        if "materials" in data:
            return reply(outline())
        name = data["group"]
        entered.add(name)
        if len(entered) == 3:
            ready.set()
        if name == "foundation":
            await asyncio.wait_for(ready.wait(), 3)
            result = group_response(name)
            del result["modules"]
            return reply(result)
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cancelled.add(name)

    repo.model.ainvoke.side_effect = generate
    turn = unbound(repo)
    result = await asyncio.wait_for(refresh(repo, turn, force_rebuild=True), 15)
    assert result["details"]["stage"] == "groups"
    [record] = [r for r in caplog.records if "failure_stage=groups" in r.getMessage()]
    message = record.getMessage()
    assert "failure_step=parse field=modules reason=missing" in message
    assert "group=foundation document_kind=architecture" in message
    assert not record.exc_info and "app.py" not in message
    assert "field=modules" not in str(result)
    assert cancelled == {"business", "engineering"}
    row = await state(repo)
    assert row.status == "failed" and row.claim_expires_at is None and row.commit_sha == repo.old
    assert await text(repo) == old and not turn.events.drain()
    assert (await refresh(repo, turn))["details"]["reused"] and repo.model.ainvoke.await_count == 4


async def test_grouped_receipt_recovers_without_generating_again(repo, monkeypatch):  # noqa: F811
    sha = prepare(repo)

    async def generate(messages, config):
        data = json.loads(messages[1].content)
        if "materials" in data:
            return reply(outline())
        return reply(group_response(data["group"]))

    publish = repository_memory.publish_documents

    async def interrupt(*args):
        await publish(*args)
        raise RuntimeError("interrupted after the separate store committed")

    repo.model.ainvoke.side_effect = generate
    turn = unbound(repo)
    with monkeypatch.context() as patch:
        patch.setattr(repository_memory, "publish_documents", interrupt)
        error = await refresh(repo, turn)
    assert error["details"]["stage"] == "publish" and "未确认" in error["message"]
    assert not turn.events.drain() and (await state(repo)).commit_sha is None
    assert not (await repo.service.read_index(repo.session, repo.db.binding_id)).content
    next_turn = unbound(repo)
    result = await refresh(repo, next_turn)
    assert result["mode"] == "recovery" and result["commit_sha"] == sha
    assert repo.model.ainvoke.await_count == 4 and len(next_turn.events.drain()) == 1
    assert "Python" in (await repo.service.read_index(repo.session, repo.db.binding_id)).content


async def test_large_evidence_is_summarized_inside_actual_window_and_shared_turn_limit():
    memory = TurnMemory()
    active = peak = 0
    summarized = set()

    async def generate(messages, config):
        nonlocal active, peak
        assert _tokens(messages) <= input_limit(client)
        data = json.loads(messages[1].content)
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            if "group" in data:
                return reply(group_response(data["group"]))
            if "evidence" in messages[0].content:
                paths = {x["path"] for x in data["materials"]}
                summarized.update(paths)
                note = {"summary": "代码证据", "source_paths": sorted(paths), "slug": "unused"}
                return reply({"evidence": [note], "metadata": "unused"})
            assert all(set(item) == {"summary", "source_paths"} for item in data["materials"])
            return reply(outline())
        finally:
            active -= 1

    client = SimpleNamespace(profile={"max_input_tokens": 6000}, ainvoke=generate)
    docs = await asyncio.gather(*(
        generate_documents(MemoryModel(client, 5, memory.model_slots), snapshot(5000), ())
        for _ in range(2)
    ))
    assert len(docs[0]) == len(docs[1]) == 7
    assert summarized == snapshot().excerpts.keys()
    assert peak == 3 and active == 0


@pytest.mark.parametrize("bad", ["source", "secret", "duplicate", "outside", "domain", "type", "total", "collision"])
async def test_group_validation_rejects_unsupported_materials(bad):
    async def generate(messages, config):
        data = json.loads(messages[1].content)
        if "materials" in data:
            plan = outline()
            if bad == "source":
                plan["modules"][0]["source_paths"] = ["not-read.py"]
            if bad == "secret":
                plan["modules"][0]["summary"] = "private-value"
            if bad == "duplicate":
                plan["domains"] *= 2
            return reply(plan)
        group = data["group"]
        result = group_response(group)
        if bad == "collision" and group == "foundation":
            result["documents"] = [{**result["modules"], "kind": "architecture", "slug": "directory"}]
        if group == "business":
            docs = result["documents"]
            if bad == "outside":
                docs[0]["source_paths"] = ["tests.py"]
            if bad == "domain":
                docs[0]["domain"] = "missing"
            if bad == "type":
                docs.append({"kind": "risks", "content": "unsupported", "source_paths": ["users.py"]})
        if bad == "total" and group == "engineering":
            result["documents"] = [{**result["documents"][0], "slug": f"test-{i}"} for i in range(35)]
        return reply(result)

    model = SimpleNamespace(ainvoke=AsyncMock(side_effect=generate))
    with pytest.raises(ValueError):
        await generate_documents(model, snapshot(), ("private-value",))
    assert model.ainvoke.await_count == (1 if bad in {"source", "secret", "duplicate"} else 4)


async def test_partial_snapshot_records_scope_in_published_directory():
    data = snapshot()
    partial = MemorySnapshot(data.commit, (*data.paths, "unread.py"), data.excerpts)

    async def generate(messages, config):
        payload = json.loads(messages[1].content)
        if "materials" in payload:
            return reply(outline())
        return reply(group_response(payload["group"]))

    docs = await generate_documents(SimpleNamespace(ainvoke=generate), partial, ())
    directory = next(d for d in docs if d.kind == "directory")
    assert "10 个候选文件中读取 9 个" in directory.content
