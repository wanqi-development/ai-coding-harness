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
from tests.memory_generation import publications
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


@pytest.mark.parametrize("reverse", [False, True])
async def test_grouped_full_refresh_publishes_once_after_all_writers(repo, reverse):  # noqa: F811
    sha = prepare(repo)
    entered = set()
    ready = asyncio.Event()
    data = response()
    data["documents"] = group_response("business")["documents"] + group_response("engineering")["documents"]
    repo.model.ainvoke.return_value = reply(data)

    async def generate(fixed):
        assert fixed["commit"] == sha
        kind = next(iter(fixed["targets"].values()))["kind"]
        entered.add(kind)
        if len(entered) == 3:
            ready.set()
        await asyncio.wait_for(ready.wait(), 5)
        assert await text(repo) is None
        result = json.loads(repo.client.write(fixed).content)
        return reply(dict(reversed(result.items())) if reverse else result)

    repo.client.writer.side_effect = generate
    turn = unbound(repo)
    result = await refresh(repo, turn)
    assert result["updated"] and result["commit_sha"] == sha
    assert entered == {"profile", "domain", "feature", "operation"}
    assert "Python" in await text(repo)
    assert "框架调用模块" in await text(repo, "architecture/overview.md")
    assert "示例" in await text(repo, "architecture/modules.md")
    assert "app.py 是启动入口" in await text(repo, "architecture/directory.md")
    assert "login.md" in await text(repo, "domains/users.md")
    events = turn.events.drain()
    assert [e["type"] for e in events].count("memory_changed") == 1
    progress = [e for e in events if e["type"] == "memory_progress"]
    assert progress[0]["total"] is None
    assert progress[-1]["status"] == "published"
    assert progress[-1]["total"] == progress[-1]["completed"] == progress[-1]["created"] == 7
    assert progress[-1]["commit"] == sha and len({p["refresh_id"] for p in progress}) == 1
    assert repo.client.writer.await_count == 4 and (await state(repo)).claim_expires_at is None


async def test_invalid_group_preserves_independent_siblings_before_releasing_claim(repo, caplog):  # noqa: F811
    caplog.set_level("INFO", logger=repository_memory.__name__)
    await initialize(repo)
    old = await text(repo)
    prepare(repo)
    repo.model.ainvoke.return_value = reply(response())
    succeeded = set()

    async def generate(fixed):
        kind = next(iter(fixed["targets"].values()))["kind"]
        if kind == "profile":
            return reply({"private-field": "private-response"})
        await asyncio.sleep(0.01)
        succeeded.add(kind)
        return repo.client.write(fixed)

    repo.client.writer.side_effect = generate
    turn = unbound(repo)
    result = await refresh(repo, turn, force_rebuild=True)
    assert result["details"]["stage"] == "generate"
    assert "event=node_failure" in caplog.text and "node=foundation" in caplog.text
    assert "private-" not in caplog.text and "app.py" not in caplog.text
    assert "field=" not in str(result)
    assert succeeded == {"domain", "feature"}
    row = await state(repo)
    assert row.status == "failed" and row.claim_expires_at is None and row.commit_sha == repo.old
    events = turn.events.drain()
    assert all(e["type"] != "memory_changed" for e in events)
    assert events[-1]["completed"] == 2 and events[-1]["failed"] == 4
    assert await text(repo) == old
    assert (await refresh(repo, turn))["details"]["reused"] and repo.model.ainvoke.await_count == 1


async def test_grouped_receipt_recovers_without_generating_again(repo, monkeypatch):  # noqa: F811
    sha = prepare(repo)
    publish = repository_memory.publish_documents

    async def interrupt(*args):
        await publish(*args)
        raise RuntimeError("interrupted after the separate store committed")

    turn = unbound(repo)
    with monkeypatch.context() as patch:
        patch.setattr(repository_memory, "publish_documents", interrupt)
        error = await refresh(repo, turn)
    assert error["details"]["stage"] == "publish" and "未确认" in error["message"]
    assert not publications(turn) and (await state(repo)).commit_sha is None
    assert not (await repo.service.read_index(repo.session, repo.db.binding_id)).content
    next_turn = unbound(repo)
    result = await refresh(repo, next_turn)
    assert result["mode"] == "recovery" and result["commit_sha"] == sha
    assert repo.model.ainvoke.await_count == 1 and repo.client.writer.await_count == 3
    assert len(publications(next_turn)) == 1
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
