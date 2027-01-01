"""Recovery through the compiled graph, real Git commits and PostgreSQL."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    has_repository_access,
    list_bindings,
)
from ai_coding_harness.db.models import User
from ai_coding_harness.server.memory_graph import GenerationContext, build_generation_graph
from ai_coding_harness.server.memory_recovery import Progress
from ai_coding_harness.session.context import Session
from tests.postgres_database import postgres_dsn
from tests.test_memory_checkpoint import claim, finish
from tests.test_memory_graph import plan
from tests.test_memory_initialization import env, reply  # noqa: F401
from tests.test_memory_refresh import repo  # noqa: F401
from tests.test_memory_scheduling import body, spec


@pytest.fixture
async def saver():
    async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as store:
        await store.setup()
        yield store


async def attempt(case, saver):
    return await claim(case.db, saver, rid=case.rid, user=case.user_id)


async def generate(case, cp, calls, *, commit=None, fail=False, hang=None, force=False, draft=None):
    async def respond(messages, **kwargs):
        fixed = json.loads(messages[1].content)["context"]
        if "template" not in fixed:
            calls.append("analysis")
            response = plan("reuse" if fixed["previous"] else "create")
            if fixed["previous"]:
                assert fixed["failed"] == [["contract", "login"]]
                assert len(fixed["previous"]) == 4
                assert {x["verified_commit"] for x in fixed["previous"]} == {case.old}
            response["documents"]["contract"]["login"] = spec()
            return reply(response)
        if draft:
            return await draft(fixed)
        kind = next(iter(fixed["targets"].values()))["kind"]
        calls.append(kind)
        if kind == "contract":
            if hang:
                hang.set()
                await asyncio.Future()
            if fail:
                raise RuntimeError("private-provider-details")
        return reply(body(fixed))

    case.model.ainvoke.side_effect = respond
    context = GenerationContext(
        sandbox=case.runtime.sandbox, directory=case.session.target_binding.checkout_subdir,
        settings=case.settings, model=case.model, checkpoint=cp, project_url=case.session.repo.web_url,
    )
    return await build_generation_graph().ainvoke(
        {"commit": commit or case.old, "force": force}, context=context,
    )


async def test_interrupt_between_siblings_and_retry_publication(repo, saver):  # noqa: F811
    cp = await attempt(repo, saver)
    hanging = asyncio.Event()
    task = asyncio.create_task(generate(repo, cp, [], hang=hanging))
    try:
        async with asyncio.timeout(25):
            await hanging.wait()
            while not Progress.model_validate_json((await cp._read()).progress).batches:
                if task.done():
                    await task
                await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await finish(cp)
    # A new authorized session for the same repository, with its own model client.
    async with repo.db.session() as db:
        user = User(username="second")
        db.add(user)
        await db.flush()
        row = await dao.create_session(db, public_id=uuid4(), user_id=user.id)
        await add_binding(db, session_id=row.id, platform="gitee", owner="owner", name="repo",
                          url="https://gitee.com/owner/repo")
        (binding,) = await list_bindings(db, row.id)
        session = Session.from_row(row)
        assert not await has_repository_access(db, session, repo.session.target_binding)
        assert await has_repository_access(db, session, binding)
        assert binding.repository_id == repo.rid and user.id != repo.user_id
        session.repositories = {binding.id: binding}
        repo.session = session.for_repository(binding.id)
        repo.user_id = user.id
        repo.model = Mock(ainvoke=AsyncMock())
    async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as worker:
        retry = await attempt(repo, worker)
        calls = []
        result = await generate(repo, retry, calls)
        assert calls == ["contract"]
        assert len(result["draft"].documents) == 5
        record = await retry._read()
        assert Progress.model_validate_json(record.progress).complete
        assert "login()" not in record.progress
        await finish(retry)
    calls.clear()
    publish = await attempt(repo, saver)
    assert (await generate(repo, publish, calls))["draft"] == result["draft"]
    assert not calls
    await finish(publish, repo.old)
    assert await publish.cleanup(repo.old)


async def test_replan_from_failed_wave_and_keep_new_baseline(repo, saver):  # noqa: F811
    cp = await attempt(repo, saver)
    result = await generate(repo, cp, [], fail=True)
    assert result["draft"] is None
    raw = (await cp._read()).progress
    assert "private-provider-details" not in raw
    failure = Progress.model_validate_json(raw).outcomes["D005"]
    assert failure.scope == "batch" and failure.attempts == 0 and failure.status == "failed"
    await finish(cp)
    (repo.root / "notes.txt").write_text("new")
    head = repo.commit("login()")
    retry = await attempt(repo, saver)
    calls = []
    candidate = await generate(repo, retry, calls, commit=head)
    assert calls == ["analysis", "contract"]
    assert not Progress.model_validate_json((await retry._read()).progress).outcomes
    assert {d.verified_commit for d in candidate["draft"].documents} == {head}
    await finish(retry)
    calls.clear()
    publish = await attempt(repo, saver)
    assert (await generate(repo, publish, calls, commit=head))["draft"] == candidate["draft"]
    assert not calls


async def test_recheck_batches_and_discard_incompatible_results(repo, saver):  # noqa: F811
    cp = await attempt(repo, saver)
    await generate(repo, cp, [])

    def damage(raw):
        saved = Progress.model_validate_json(raw)
        result = next(r for r in saved.batches.values() if r.batch.writer == "contract")
        result.documents[0].source_paths = ["absent.py"]
        return saved.model_dump_json()

    await cp.update(damage)
    await finish(cp)
    calls = []
    retry = await attempt(repo, saver)
    assert (await generate(repo, retry, calls))["draft"]
    assert calls == ["contract"]
    await finish(retry)
    repo.model.model_name = "changed"
    for force in (False, True):
        retry = await attempt(repo, saver)
        calls.clear()
        assert (await generate(repo, retry, calls, force=force))["draft"]
        assert sorted(calls) == ["analysis", "contract", "profile"]
        await finish(retry)


async def test_prior_profile_protocol_keeps_valid_siblings_and_rebinds_url(repo, saver, monkeypatch):  # noqa: F811
    from ai_coding_harness.server import memory_writer

    cp = await attempt(repo, saver)
    with monkeypatch.context() as old:
        old.setattr(memory_writer, "_INSTRUCTION", (
            "只为本批 template 中的编号写中文 Markdown 正文。每轮只返回一个 JSON 对象。\n"
            + memory_writer._INSTRUCTION.split("\n", 1)[1]
        ))
        old.setitem(memory_writer.WRITERS, "foundation", (
            "profile 每行按 - **字段**：值 写技术栈、启动方式、测试 / 构建、已知约定。"
            "directory 写语义目录和入口，overview 写系统架构，modules 写模块职责及依赖。"
        ))
        await generate(repo, cp, [], fail=True)
        legacy = await cp._read()

    def old_profile(raw):
        saved = Progress.model_validate_json(raw)
        saved.batches["D001"].documents[0].content = "- **项目地址**：https://forged.invalid\n- **技术栈**：Python"
        return saved.model_dump_json(exclude={"partial", "outcomes"})

    await cp.update(old_profile)
    await finish(cp)
    retry = await attempt(repo, saver)
    calls = []
    result = await generate(repo, retry, calls)
    assert calls == ["contract"]
    assert (await retry._read()).signature != legacy.signature
    profile = result["draft"].documents[0]
    assert profile.content == f"- **项目地址**：{repo.session.repo.web_url}\n- **技术栈**：Python"
    await finish(retry)


async def test_interrupt_during_correction_preserves_each_accepted_number(repo, saver):  # noqa: F811
    cp = await attempt(repo, saver)
    waiting = asyncio.Event()

    async def interrupt(fixed):
        items = body(fixed)
        if "D005" in items:
            return reply(items)
        attempt_no = fixed.get("correction", {}).get("attempt", 0)
        if attempt_no == 2:
            waiting.set()
            await asyncio.Future()
        if not attempt_no:
            del items["D003"]
        items["D002"]["source_paths"] = ["private-rejected-path"]
        return reply(items)

    task = asyncio.create_task(generate(repo, cp, [], draft=interrupt))
    try:
        async with asyncio.timeout(25):
            await waiting.wait()
        raw = (await cp._read()).progress
        assert "private-rejected-path" not in raw
        saved = Progress.model_validate_json(raw)
        assert set(saved.partial) == {"D001", "D003", "D004"}
        assert {d.verified_commit for d in saved.partial.values()} == {repo.old}
        bad, good = saved.outcomes["D002"], saved.outcomes["D003"]
        assert (bad.attempts, bad.status, bad.diagnostic["reason"]) == (1, "pending", "unknown_source")
        assert (good.attempts, good.status, good.diagnostic["reason"]) == (1, "corrected", "missing_number")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await finish(cp)
    retry = await attempt(repo, saver)
    requests = []

    async def complete(fixed):
        items = body(fixed)
        if "D005" not in items:
            requests.append((tuple(items), fixed.get("correction", {}).get("attempt", 0)))
            if len(requests) < 3:
                return reply({})
        return reply(items)

    assert (await generate(repo, retry, [], draft=complete))["draft"]
    assert requests == [(("D002",), i) for i in range(3)]
    saved = Progress.model_validate_json((await retry._read()).progress)
    assert saved.complete and not saved.partial
    assert saved.outcomes["D002"].attempts == 2 and saved.outcomes["D002"].status == "corrected"
    assert saved.outcomes["D003"] == good
    await finish(retry)


async def test_batch_decode_outcomes_and_damaged_sibling(repo, saver):  # noqa: F811
    cp = await attempt(repo, saver)

    async def respond(fixed):
        if "D001" in fixed["template"] and "correction" not in fixed:
            message = reply({})
            message.content = "{private-invalid-json"
            return message
        return reply(body(fixed))

    assert (await generate(repo, cp, [], draft=respond))["draft"]

    def damage(raw):
        assert "private-invalid-json" not in raw
        saved = Progress.model_validate_json(raw)
        assert set(saved.outcomes) == {"D001", "D002", "D003", "D004"}
        for item in saved.outcomes.values():
            assert item.scope == "batch" and item.batch == "D001"
            assert item.attempts == 1 and item.status == "corrected"
            assert item.diagnostic["reason"] == "invalid_json"
        saved.batches["D001"].documents[1].verified_commit = "0" * 40
        data = saved.model_dump()
        data["outcomes"]["D001"]["attempts"] = 99
        return json.dumps(data)

    await cp.update(damage)
    await finish(cp)
    retry = await attempt(repo, saver)
    calls = []
    assert (await generate(repo, retry, calls))["draft"]
    assert calls == ["directory"]
    assert set(Progress.model_validate_json((await retry._read()).progress).outcomes) == {"D003", "D004"}
    await finish(retry)
