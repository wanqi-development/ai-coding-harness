"""Authorized reads follow complete publications, including same-commit replacements."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ai_coding_harness.agent.middleware.repository_access import resolve_resource
from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import (
    add_binding,
    list_bindings,
    repository_index,
)
from ai_coding_harness.db.models import SessionRepository
from ai_coding_harness.session.context import Session
from ai_coding_harness.tools.register import build_subagent_tools
from tests.test_manual_memory import inject, tools, unbound
from tests.test_memory_initialization import COMMIT, env, reply, response  # noqa: F401
from tests.turn_context import tool_config


async def publish(fixture, *, force_rebuild=False):
    result = await fixture.service.refresh_manual(
        fixture.session, fixture.runtime, role="orchestrate", force_rebuild=force_rebuild,
    )
    assert result["status"] == "ready"


@pytest.mark.parametrize("role", ["main", "planner", "coder", "reviewer"])
async def test_reader_resolves_session_binding_without_worktree(env, role):  # noqa: F811
    async with env.db.session() as db:
        await add_binding(db, session_id=env.session.db_id, platform="github", owner="other", name="app",
                          url="https://github.com/other/app")
        env.session.repositories = repository_index(await list_bindings(db, env.session.db_id))
    turn = unbound(env)
    turn.binding_service = SimpleNamespace(prepare=AsyncMock())
    args = {"session_repo_id": env.db.binding_id, "path": "features/login.md"}
    assert await resolve_resource(turn, env.settings, role, "read_repo_memory", args) is None
    turn.binding_service.prepare.assert_not_called()
    if role == "main":
        reader = tools(env, turn.session, turn.runtime)["read_repo_memory"]
    else:
        available = build_subagent_tools(
            role, env.settings, SimpleNamespace(name="search"), SimpleNamespace(name="fetch"),
            turn.session, turn.runtime, database=env.db, repository_memory=env.service, store=env.store,
        )
        reader = next(tool for tool in available if tool.name == "read_repo_memory")
    config = tool_config(turn)
    assert "session_repo_id" in await reader.ainvoke({"path": "index"}, config=config)
    assert "尚未初始化" in await reader.ainvoke(args, config=config)
    env.model.ainvoke.assert_not_called()
    assert "Python" in await reader.ainvoke({**args, "path": "index"}, config=config)
    assert "示例" in await reader.ainvoke(args, config=config)
    assert "文档不存在" in await reader.ainvoke({**args, "path": "outside.md"}, config=config)
    assert turn.workspace is None and not turn.resources and turn.task_id is None
    env.model.ainvoke.assert_awaited_once()


async def test_cross_session_same_sha_change_during_detail_read(env, monkeypatch):  # noqa: F811
    await publish(env)
    async with env.db.session() as db:
        second = Session.from_row(await dao.create_session(db, public_id=uuid4(), user_id=env.user_id))
        await add_binding(db, session_id=second.db_id, platform="gitee", owner="OWNER", name="REPO",
                          url="https://gitee.com/OWNER/REPO")
        second.repositories = repository_index(await list_bindings(db, second.db_id))
    key, = second.repositories
    assert key != env.db.binding_id
    turn = unbound(env)
    reader = tools(env, turn.session, turn.runtime)["read_repo_memory"]
    config = tool_config(turn)
    assert "Python" in await reader.ainvoke({"path": "index"}, config=config)
    draft = response()
    draft["profile"]["content"] = "- **技术栈**：Rust"
    draft["documents"][0]["content"] = "新版登录正文"
    env.model.ainvoke.return_value = reply(draft)
    get = env.store.aget
    changed = False

    async def replace_after_read(namespace, path, **kwargs):
        nonlocal changed
        item = await get(namespace, path, **kwargs)
        if not changed and path.endswith("/features/login.md"):
            changed = True
            await publish(env, force_rebuild=True)
        return item

    monkeypatch.setattr(env.service, "store", SimpleNamespace(aget=replace_after_read, abatch=env.store.abatch))
    detail = await env.service.read_document(second, key, "features/login.md")
    assert changed and not detail.missing and "新版登录正文" in detail.content
    current = await env.service.read_index(second, key)
    assert current.commit_sha == COMMIT and "Rust" in current.content
    assert "Rust" in await reader.ainvoke({"path": "index.md"}, config=config)
    assert "新版登录正文" in await reader.ainvoke({"path": "features/login.md"}, config=config)


async def test_store_outage_and_tampering_never_use_cached_body(env, monkeypatch):  # noqa: F811
    await publish(env)
    turn = unbound(env)
    call = tools(env, turn.session, turn.runtime)["read_repo_memory"]
    config = tool_config(turn)
    with monkeypatch.context() as patch:
        patch.setattr(env.service, "store", SimpleNamespace(aget=AsyncMock(side_effect=RuntimeError("private payload"))))
        msg = await call.ainvoke({"path": "index"}, config=config)
        assert "暂不可用" in msg and "private" not in msg
    assert "Python" in await call.ainvoke({"path": "index"}, config=config)
    key = env.key.replace("index.md", "features/login.md")
    await env.store.aput(MEMORIES_NAMESPACE, key, {"content": "unpublished"})
    bad = await env.service.read_document(env.session, env.db.binding_id, "features/login.md")
    assert bad.status == "unavailable" and bad.content is None
    await env.store.aput(MEMORIES_NAMESPACE, env.key, {"content": ["legacy"]})
    assert (await env.service.read_index(env.session, env.db.binding_id)).status == "unavailable"
    env.model.ainvoke.assert_awaited_once()


async def test_actor_and_access_revocation_suppress_content_and_metadata(env, monkeypatch):  # noqa: F811
    await publish(env)
    other = replace(env.session, request_actor_id=env.user_id+1)
    assert (await env.service.read_index(other, env.db.binding_id)).status == "unavailable"
    get = env.store.aget

    async def revoke(namespace, path, **kwargs):
        if namespace == MEMORIES_NAMESPACE and path == env.key:
            async with env.db.session() as db:
                await db.delete(await db.get(SessionRepository, env.db.binding_id))
        return await get(namespace, path, **kwargs)

    monkeypatch.setattr(env.service, "store", SimpleNamespace(aget=revoke))
    result = await env.service.read_index(env.session, env.db.binding_id)
    assert result.status == "unavailable" and not result.content and not result.documents
    assert not result.path and not result.base_ref and not result.commit_sha and not result.refreshed_at


async def test_shared_branch_is_verified_before_reusing_memory(env, monkeypatch):  # noqa: F811
    await publish(env)
    env.settings.gitee_base_branch = ""
    remote = SimpleNamespace(get_repo=AsyncMock(return_value={"default_branch": "main"}),
                             get_branch=AsyncMock(return_value={"name": "main", "commit": {"sha": COMMIT}}))
    monkeypatch.setattr("ai_coding_harness.server.repository_memory._platform_client", lambda *_: remote)
    env.service.workspaces.resolve_repository_base.reset_mock()
    assert (await env.service.read_index(env.session, env.db.binding_id)).status == "ready"
    detail = await env.service.read_document(env.session, env.db.binding_id, "history/changes.md")
    assert detail.status == "ready" and detail.content
    remote.get_repo.assert_awaited_once()
    env.service._defaults.clear()
    remote.get_repo.side_effect = ValueError("private")
    assert (await env.service.read_index(env.session, env.db.binding_id)).status == "unavailable"
    env.settings.gitee_base_branch = "dev"
    assert (await env.service.read_index(env.session, env.db.binding_id)).status == "conflict"
    env.service.workspaces.resolve_repository_base.assert_not_called()


async def test_refreshing_and_failed_states_only_return_verified_old_content(env):  # noqa: F811
    await publish(env)
    async with env.db.session() as db:
        state = await dao.get_memory_state(db, repository_id=env.rid)
        version = await dao.begin_memory_update(db, repository_id=env.rid, base_ref="main", version=state.version)
    result = await env.service.read_index(env.session, env.db.binding_id)
    assert result.status == "refreshing" and "旧版" in result.notice and "Python" in result.content
    async with env.db.session() as db:
        await dao.finish_memory_update(db, repository_id=env.rid, version=version)
    result = await env.service.read_document(env.session, env.db.binding_id, "features/login.md")
    assert result.status == "stale" and "旧版" in result.notice and "示例" in result.content
    assert "旧版" in await inject(env, TurnContext(env.session, env.runtime, TurnRequest()))


async def test_abandoned_initialization_is_recovered_only_on_conversational_use(env):  # noqa: F811
    async with env.db.session() as db:
        state = await dao.ensure_memory_base(db, repository_id=env.rid, user_id=env.user_id, base_ref="main")
        await dao.begin_memory_update(db, repository_id=env.rid, base_ref="main", version=state.version)
    current = await env.service.read_index(env.session, env.db.binding_id)
    assert current.status == "initializing" and not current.content and not current.can_initialize
    async with env.db.session() as db:
        state = await dao.get_memory_state(db, repository_id=env.rid)
        state.updated_at = datetime.now(UTC) - timedelta(days=1)
    expired = await env.service.read_index(env.session, env.db.binding_id)
    assert expired.can_initialize and not expired.content
    env.model.ainvoke.assert_not_called()
    assert "Python" in await inject(env, TurnContext(env.session, env.runtime, TurnRequest()))
    env.model.ainvoke.assert_awaited_once()
