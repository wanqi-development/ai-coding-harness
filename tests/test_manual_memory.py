"""Coding-only, session-scoped incremental refresh and explicit rebuilds."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select

from ai_coding_harness.agent.memory_state import manual_memory_target
from ai_coding_harness.agent.middleware.memory import build_memory_middleware
from ai_coding_harness.agent.profiles import ORCHESTRATE_FORM
from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import SessionRepository, User, WorkTask
from ai_coding_harness.server.turn.continuation import TurnContinuation
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.register import build_main_tools
from tests.memory_generation import publications
from tests.test_memory_initialization import (
    COMMIT,
    env,  # noqa: F401 - shared PostgreSQL fixture
    reply,
    response,
)
from tests.turn_context import tool_config


def tools(fixture, session, runtime):
    available = build_main_tools(
        fixture.settings, SimpleNamespace(name="search"), SimpleNamespace(name="fetch"),
        session, runtime, database=fixture.db, repository_memory=fixture.service, store=fixture.store,
    )
    return {item.name: item for item in available}


def unbound(fixture):
    session = replace(fixture.session, _target_id=None)
    runtime = SandboxRuntime(fixture.runtime.sandbox, fixture.runtime.backend)
    return TurnContext(session, runtime, TurnRequest(message="刷新仓库记忆"))


async def refresh(fixture, turn, **options):
    tool = tools(fixture, turn.session, turn.runtime)["refreshRepositoryMemory"]
    return json.loads(await tool.ainvoke({"session_repo_id": fixture.db.binding_id, **options}, config=tool_config(turn)))


async def inject(fixture, turn):
    middleware = build_memory_middleware(
        fixture.settings, turn.session.repo, turn.runtime.backend, form="qa", dynamic=True,
        service=fixture.service, model_role="qa",
    )
    request = SimpleNamespace(runtime=SimpleNamespace(context=turn), system_message=None,
                              override=lambda system_message: system_message)
    return await middleware.awrap_model_call(request, AsyncMock(side_effect=lambda message: message.content))


async def test_unbound_refresh_reports_changes_and_reverifies_same_commit(env, caplog):  # noqa: F811
    caplog.set_level("INFO", logger="ai_coding_harness.server.repository_memory")
    turn = unbound(env)
    result = await refresh(env, turn)
    assert result["ok"] and result["mode"] == "initial" and result["previous_sha"] is None
    assert result["duration_ms"] >= 0
    assert (result["status"], result["base_ref"], result["commit_sha"]) == ("ready", "main", COMMIT)
    assert result["updated"] and "features/login.md" in result["changes"]["added"]
    [notification] = publications(turn)
    assert notification["type"] == "memory_changed" and notification["repository_id"] == env.rid
    again = await refresh(env, turn)
    assert not publications(turn)
    assert again["status"] == "ready" and not again["updated"]
    assert again["mode"] == "unchanged" and again["previous_sha"] == COMMIT
    assert again["reused"] and again["completed_mode"] == "initial"
    assert "trigger=manual mode=initial status=ready" in caplog.text
    assert "trigger=manual mode=unchanged status=ready" in caplog.text
    assert not any(again["changes"].values())
    env.model.ainvoke.assert_awaited_once()
    forced = await refresh(env, unbound(env), force_rebuild=True)
    assert forced["mode"] == "forced" and not forced["updated"]
    assert env.model.ainvoke.await_count == 2
    assert turn.workspace is None and turn.session.target_binding is None
    async with env.db.session() as db:
        assert await db.scalar(select(WorkTask)) is None


async def test_multiple_repositories_requires_binding_and_preserves_active_task(env):  # noqa: F811
    async with env.db.session() as db:
        await add_binding(db, session_id=env.session.db_id, platform="gitee", owner="another", name="project",
                          url="https://gitee.com/another/project")
        env.session.repositories = repository_index(await list_bindings(db, env.session.db_id))
    other = next(key for key in env.session.repositories if key != env.db.binding_id)
    session = env.session.for_repository(other)
    task = TaskContext(session.db_id, other, "/project/task", task_id=77, branch="work")
    runtime = Workspace(env.runtime.sandbox, env.runtime.backend, task)
    turn = TurnContext(session, runtime, TurnRequest(message="刷新 owner/repo 的仓库记忆"))
    tool = tools(env, session, runtime)["refreshRepositoryMemory"]
    assert tool.args["session_repo_id"]["description"]
    assert tool.args["force_rebuild"]["default"] is False and tool.args["force_rebuild"]["description"]
    for invalid in ("true", "false", 1, 0, None):
        error = await refresh(env, turn, force_rebuild=invalid)
        assert error["code"] == "INVALID_ARGUMENTS"
    for args in ({}, {"session_repo_id": 0}, {"session_repo_id": True}, {"session_repo_id": other, "branch": "work"}):
        error = json.loads(await tool.ainvoke(args, config=tool_config(turn)))
        assert error["ok"] is False and error["code"] == "INVALID_ARGUMENTS"
        assert "work" not in str(error)
    assert "未绑定" in await tool.ainvoke({"session_repo_id": 9999}, config=tool_config(turn))
    env.model.ainvoke.assert_not_awaited()
    assert (await refresh(env, turn))["updated"]
    assert turn.session is session and turn.runtime is runtime and turn.task == task
    assert set(turn.memory_refresh.attempts) == {env.rid}
    assert env.service.workspaces.resolve_repository_base.await_args.args[0].target_binding.id == env.db.binding_id


async def test_no_write_with_wrong_actor_role_or_revoked_binding(env):  # noqa: F811
    turn = unbound(env)
    tool = tools(env, turn.session, turn.runtime)["refreshRepositoryMemory"]
    args = {"session_repo_id": env.db.binding_id}
    assert "缺少" in await tool.ainvoke(args)
    turn.session.request_actor_id = env.user_id + 1
    assert "不匹配" in await tool.ainvoke(args, config=tool_config(turn))
    turn.session.request_actor_id = env.user_id
    denied = await env.service.refresh_manual(env.session, env.runtime, role="qa")
    assert denied["status"] == "unavailable"
    async with env.db.session() as db:
        (await db.get(User, env.user_id)).is_active = False
    assert (await refresh(env, turn))["details"]["status"] == "unavailable"
    async with env.db.session() as db:
        (await db.get(User, env.user_id)).is_active = True
        await db.delete(await db.get(SessionRepository, env.db.binding_id))
    assert (await refresh(env, turn))["details"]["status"] == "unavailable"
    env.service.workspaces.resolve_repository_base.assert_not_awaited()
    env.model.ainvoke.assert_not_awaited()


async def test_same_sha_rechecks_access_after_receipt_verification(env, monkeypatch):  # noqa: F811
    assert (await refresh(env, unbound(env)))["updated"]
    batch = env.store.abatch

    async def revoke(ops):
        result = await batch(ops)
        async with env.db.session() as db:
            await db.delete(await db.get(SessionRepository, env.db.binding_id))
        return result

    monkeypatch.setattr(env.service, "store", SimpleNamespace(aget=env.store.aget, abatch=revoke))
    result = await refresh(env, unbound(env))
    assert not result["ok"] and result["details"]["status"] == "unavailable"
    env.model.ainvoke.assert_awaited_once()


async def test_force_cannot_override_another_users_baseline(env):  # noqa: F811
    from ai_coding_harness.db import dao

    async with env.db.session() as db:
        other = User(username="other")
        db.add(other)
        await db.flush()
        await dao.ensure_memory_base(db, repository_id=env.rid, user_id=other.id, base_ref="dev")
    result = await refresh(env, unbound(env), force_rebuild=True)
    assert not result["ok"] and result["details"]["status"] == "conflict"
    env.service.workspaces.resolve_repository_base.assert_not_awaited()
    env.model.ainvoke.assert_not_awaited()


async def test_refresh_reinjects_updated_index_and_preserves_inventory(env):  # noqa: F811
    turn = TurnContext(env.session, env.runtime, TurnRequest(message="刷新仓库记忆"))
    assert "Python" in await inject(env, turn)
    turn = TurnContext(env.session, env.runtime, TurnRequest(message="全量重建仓库记忆"))
    draft = response()
    draft["profile"]["content"] = "- **技术栈**：Rust"
    env.model.ainvoke.return_value = reply(draft)
    result = await refresh(env, turn, force_rebuild=True)
    assert result["mode"] == "forced"
    duplicate = await refresh(env, turn, force_rebuild=True)
    assert duplicate["reused"] and duplicate["completed_mode"] == "forced"
    assert not result["changes"]["removed"]
    assert "index.md" in result["changes"]["modified"]
    body = await inject(env, turn)
    assert "Rust" in body and "features/login.md" in body
    assert env.model.ainvoke.await_count == 2

    # A full plan may not silently drop a prior feature even when explicitly forced.
    draft["documents"].pop(0)
    env.model.ainvoke.return_value = reply(draft)
    incomplete = unbound(env)
    rejected = await refresh(env, incomplete, force_rebuild=True)
    assert not rejected["ok"] and not publications(incomplete)
    assert "features/login.md" in (await env.service.read_index(env.session, env.db.binding_id)).content


async def test_failure_uses_only_a_trusted_same_branch_version(env):  # noqa: F811
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    assert (await refresh(env, turn))["updated"]
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    env.model.ainvoke.side_effect = RuntimeError("raw private error")
    failed = await refresh(env, turn, force_rebuild=True)
    assert not failed["details"]["updated"] and "生成" in failed["message"] and "raw private" not in str(failed)
    body = await inject(env, turn)
    assert "旧版" in body and "Python" in body
    assert "旧版" in await inject(env, TurnContext(env.session, env.runtime, TurnRequest()))
    env.settings.gitee_base_branch = "release"
    env.service.workspaces.resolve_repository_base.side_effect = ValueError("raw private error")
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    failed = await refresh(env, turn)
    assert "目标分支" in failed["message"] and failed["details"]["base_ref"] == "release"
    body = await inject(env, turn)
    assert "Python" not in body and "直接核验代码" in body
    assert await env.store.aget(MEMORIES_NAMESPACE, env.key)


async def test_refresh_timeout_does_not_retry_generation_on_next_model_call(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr("langchain.agents.middleware.model_retry.calculate_delay", lambda *a, **kw: 0)

    async def slow(*args, **kwargs):
        await asyncio.Event().wait()

    env.settings.memory_model_timeout_seconds = 1
    env.model.ainvoke.side_effect = slow
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    failed = await refresh(env, turn)
    assert "超时" in failed["message"] and not failed["details"]["updated"]
    assert failed["details"]["stage"] == "generate" and failed["details"]["timed_out"]
    # One invocation plus the three retries shared with normal agent calls.
    attempts = env.model.ainvoke.await_count
    assert attempts == 4
    again = await refresh(env, turn, force_rebuild=True)
    assert again["message"] == failed["message"] and again["details"]["reused"]
    env.service.workspaces.resolve_repository_base.assert_awaited_once()
    assert "直接核验代码" in await inject(env, turn)
    assert env.model.ainvoke.await_count == attempts


async def test_lazy_failure_shared_with_reader_and_manual_until_new_turn(env):  # noqa: F811
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    assert await env.service.refresh_changed(env.session, env.runtime, "qa", turn=turn) == {env.rid: "idle"}
    assert not turn.memory_refresh.attempts
    env.model.ainvoke.side_effect = RuntimeError("private provider error")
    assert "直接核验代码" in await inject(env, turn)
    reader = tools(env, turn.session, turn.runtime)["read_repo_memory"]
    assert "不可用" in await reader.ainvoke({"path": "index"}, config=tool_config(turn))
    error = await refresh(env, turn, force_rebuild=True)
    assert error["details"]["stage"] == "generate" and error["details"]["reused"]
    assert "private" not in str(error)
    env.model.ainvoke.assert_awaited_once()
    env.model.ainvoke.side_effect = None
    result = await refresh(env, unbound(env))
    assert result["mode"] == "initial" and result["updated"]
    assert env.model.ainvoke.await_count == 2


async def test_concurrent_initialization_manual_and_read_share_one_publication(env):  # noqa: F811
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    started, release = asyncio.Event(), asyncio.Event()

    async def generate(*args, **kwargs):
        started.set()
        await release.wait()
        return reply(response())

    env.model.ainvoke.side_effect = generate
    leader = asyncio.create_task(inject(env, turn))
    try:
        await asyncio.wait_for(started.wait(), 5)
        follower = asyncio.create_task(refresh(env, turn, force_rebuild=True))
        reader = asyncio.create_task(env.service.conversation_index(turn, env.db.binding_id, "qa"))
        await asyncio.sleep(0)
        assert not follower.done() and not reader.done()
    finally:
        release.set()
    body, result, index = await asyncio.gather(leader, follower, reader)
    assert "Python" in body and "Python" in index.content
    assert result["reused"] and result["completed_mode"] == "initial"
    assert len(publications(turn)) == 1
    env.model.ainvoke.assert_awaited_once()
    env.service.workspaces.resolve_repository_base.assert_awaited_once()


async def test_repository_locks_and_failures_are_independent(env):  # noqa: F811
    async with env.db.session() as db:
        await add_binding(db, session_id=env.session.db_id, platform="gitee", owner="another", name="project",
                          url="https://gitee.com/another/project")
        env.session.repositories = repository_index(await list_bindings(db, env.session.db_id))
    other = next(key for key in env.session.repositories if key != env.db.binding_id)
    turn = unbound(env)
    started, release = asyncio.Event(), asyncio.Event()

    async def resolve(session, runtime):
        if session.target_binding.repository_id == env.rid:
            started.set()
            await release.wait()
            raise RuntimeError("private error")
        return "main", COMMIT

    env.service.workspaces.resolve_repository_base.side_effect = resolve
    blocked = asyncio.create_task(refresh(env, turn))
    try:
        await asyncio.wait_for(started.wait(), 5)
        other_result = await asyncio.wait_for(refresh(env, turn, session_repo_id=other), 5)
        assert other_result["updated"]
    finally:
        release.set()
    assert (await blocked)["details"]["stage"] == "fetch"
    assert (await refresh(env, turn))["details"]["reused"]
    assert (await refresh(env, turn, session_repo_id=other))["reused"]
    env.model.ainvoke.assert_awaited_once()


async def test_owner_branch_switch_keeps_first_use_available(env, monkeypatch):  # noqa: F811
    assert (await refresh(env, unbound(env)))["updated"]
    env.settings.gitee_base_branch = "release"
    remote = SimpleNamespace(get_branch=AsyncMock(return_value={"name": "release", "commit": {"sha": COMMIT}}))
    monkeypatch.setattr("ai_coding_harness.server.repository_memory._platform_client", lambda *_: remote)
    env.service.workspaces.resolve_repository_base.return_value = ("release", COMMIT)
    turn = unbound(env)
    assert await env.service.refresh_changed(env.session, env.runtime, "qa", turn=turn) == {env.rid: "idle"}
    assert not turn.memory_refresh.attempts
    result = await refresh(env, turn)
    assert result["updated"] and result["base_ref"] == "release"


def approval_payload(turn):
    collector = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(text="", parts=[], run_events=[]),
        run_log=SimpleNamespace(usage_snapshot=dict),
    )
    return json.loads(json.dumps(TurnContinuation.capture(turn, collector, ()).to_details()))


def test_manual_memory_target_requires_an_explicit_request_and_unique_repository():
    first = SimpleNamespace(repository_id=1, full_name="team/project")
    second = SimpleNamespace(repository_id=2, full_name="team/another")
    assert manual_memory_target("PR已经合并了，我想刷新仓库记忆，", [first]) == 1
    assert manual_memory_target("请帮我全量重建一下仓库记忆", [first]) == 1
    assert manual_memory_target("强制重建仓库记忆", [first, second]) is None
    assert manual_memory_target("刷新 TEAM/project 的仓库记忆", [first, second]) == 1
    other = SimpleNamespace(repository_id=3, full_name=first.full_name)
    assert manual_memory_target("刷新 team/project 的仓库记忆", [first, other]) is None
    for message in ("不要刷新仓库记忆", "为什么要刷新仓库记忆？", "讨论下刷新仓库记忆", "刷新其他仓库记忆"):
        assert manual_memory_target(message, [first]) is None


async def test_reserved_manual_refresh_skips_implicit_generation_across_approval(env, monkeypatch):  # noqa: F811
    turn = unbound(env)
    turn.memory_refresh.manual_target = env.rid
    restored = TurnContinuation.from_details(approval_payload(turn)).restore_context(*turn.base_workspace, message="继续")
    result = await env.service.conversation_index(restored, env.db.binding_id, "qa")
    assert not result.content and not restored.memory_refresh.attempts
    env.model.ainvoke.assert_not_awaited()
    assert (await refresh(env, restored))["mode"] == "initial"

    next_turn = unbound(env)
    next_turn.memory_refresh.manual_target = env.rid
    remote = SimpleNamespace(get_branch=AsyncMock(return_value={"name": "main", "commit": {"sha": COMMIT}}))
    monkeypatch.setattr("ai_coding_harness.server.repository_memory._platform_client", lambda *_: remote)
    assert await env.service.refresh_changed(env.session, env.runtime, "orchestrate", turn=next_turn) == {env.rid: "idle"}
    remote.get_branch.assert_not_called()
    assert "Python" in (await env.service.conversation_index(next_turn, env.db.binding_id, "qa")).content
    assert (await refresh(env, next_turn))["mode"] == "unchanged"
    remote.get_branch.assert_awaited_once()
    env.model.ainvoke.assert_awaited_once()


async def test_approval_keeps_failure_but_next_message_can_refresh(env):  # noqa: F811
    turn = unbound(env)
    env.model.ainvoke.side_effect = RuntimeError("private provider error")
    failed = await refresh(env, turn, force_rebuild=True)
    saved = approval_payload(turn)
    assert "private provider error" not in str(saved)
    restored = TurnContinuation.from_details(saved).restore_context(*turn.base_workspace, message="继续")
    assert restored.memory_refresh.lock(env.rid) is not turn.memory_refresh.lock(env.rid)
    env.model.ainvoke.side_effect = None
    assert not (await env.service.conversation_index(restored, env.db.binding_id, "qa")).content
    repeated = await refresh(env, restored)
    assert repeated["message"] == failed["message"] and repeated["details"]["reused"]
    assert repeated["details"]["stage"] == "generate" and repeated["details"]["mode"] == "forced"
    env.model.ainvoke.assert_awaited_once()
    assert (await refresh(env, unbound(env)))["mode"] == "initial"


async def test_approval_keeps_full_result_without_content_or_events(env):  # noqa: F811
    turn = unbound(env)
    assert (await refresh(env, turn))["updated"]
    saved = approval_payload(turn)
    state = saved["state"]["runtime_state"]
    assert "Python" not in str(state["memory_refresh"])
    state["memory_refresh"]["99999"] = state["memory_refresh"][str(env.rid)]
    restored = TurnContinuation.from_details(saved).restore_context(*turn.base_workspace, message="继续")
    assert set(restored.memory_refresh.attempts) == {env.rid}
    assert (await refresh(env, restored, force_rebuild=True))["completed_mode"] == "initial"
    assert not publications(restored)
    env.model.ainvoke.assert_awaited_once()
    state["memory_refresh"][str(env.rid)] = {"stage": "unexpected"}
    invalid = TurnContinuation.from_details(saved).restore_context(*turn.base_workspace, message="继续")
    assert invalid.memory_refresh.attempts[env.rid].failed
    del state["memory_refresh"]
    legacy = TurnContinuation.from_details(saved).restore_context(*turn.base_workspace, message="继续")
    assert not legacy.memory_refresh.attempts


async def test_concurrent_auto_and_manual_share_generation_claim(env, monkeypatch):  # noqa: F811
    assert await env.service.ensure_initialized(env.session, env.runtime, ORCHESTRATE_FORM) == "ready"
    sha = "d" * 40
    env.service.workspaces.resolve_repository_base.return_value = ("main", sha)
    remote = SimpleNamespace()
    monkeypatch.setattr("ai_coding_harness.server.repository_memory._platform_client", lambda *_: remote)
    remote.get_branch = AsyncMock(
        return_value={"name": "main", "commit": {"sha": sha}},
    )
    env.runtime.sandbox.run.side_effect = lambda cmd, **kw: SimpleNamespace(
        exit_code=0, stdout="no" if "merge-base" in cmd else (
            "100644 blob " + "b" * 40 + "\tapp.py" if "ls-tree" in cmd else
            "b" * 40 + (":b2s=" if " scan <<'BLOBS'" in cmd else ":YXBw")
        ),
    )
    started, finish = asyncio.Event(), asyncio.Event()

    async def generate(*args, **kwargs):
        started.set()
        await finish.wait()
        return reply(response())

    env.model.ainvoke.side_effect = generate
    worker = asyncio.create_task(env.service.refresh_changed(env.session, env.runtime, "qa"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        report = await refresh(env, unbound(env))
        assert report["details"]["status"] == "busy" and not report["details"]["updated"]
    finally:
        finish.set()
    assert await worker == {env.rid: "ready"}
    assert env.model.ainvoke.await_count == 2
