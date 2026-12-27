"""Regression coverage for account isolation, atomic writes, and per-turn snapshots."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from langgraph.store.memory import InMemoryStore
from langgraph.store.postgres.aio import AsyncPostgresStore

from ai_coding_harness.agent.profiles import profile_for
from ai_coding_harness.api.routes.users import router
from ai_coding_harness.auth.middleware import AuthMiddleware
from ai_coding_harness.backends.user_preferences import (
    LEGACY_PLAN_REVISION_KEY,
    PREFERENCE_CONTEXT_MAX_CHARS,
    UserPreferenceStore,
    render_preferences,
)
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.session import manager as manager_module
from ai_coding_harness.tools.user_preferences import build_user_preference_tools
from tests.postgres_database import postgres_dsn
from tests.session_factory import single_repo_session
from tests.turn_context import turn_context

_KEY = "git.feature_branch_prefix"
_RULE = "功能需求的分支使用 `feature/` 前缀。"
_NEW_RULE = "功能需求的分支使用 `feat/` 前缀。"
_TOOL_NAMES = {"get_user_preferences", "save_user_preference", "delete_user_preference"}


async def test_postgres_concurrent_writes_persist_across_connections():
    dsn = postgres_dsn()
    async with AsyncPostgresStore.from_conn_string(dsn) as first:
        await first.setup()
        async with AsyncPostgresStore.from_conn_string(dsn) as second:
            await second.setup()
            await asyncio.gather(
                UserPreferenceStore(first, 1).save(_KEY, _RULE),
                UserPreferenceStore(second, 1).save("workflow.approval", "先确认方案再实施。"),
                UserPreferenceStore(second, 10).save(_KEY, "另一个用户的分支规则。"),
            )
            await UserPreferenceStore(second, 1).save(_KEY, _NEW_RULE)

    async with AsyncPostgresStore.from_conn_string(dsn) as reopened:
        await reopened.setup()
        mine = UserPreferenceStore(reopened, 1)
        assert render_preferences(await mine.list()) == (
            "# 用户偏好\n\n## 需求协作\n\n- 先确认方案再实施。\n"
            f"\n## Git 与分支\n\n- {_NEW_RULE}\n"
        )
        other = UserPreferenceStore(reopened, 10)
        assert (await other.get(_KEY)).content == "另一个用户的分支规则。"
        await mine.delete(_KEY)
        await mine.delete(_KEY)
        assert await mine.get(_KEY) is None
        assert await other.get(_KEY) is not None


async def test_tools_use_bound_account_and_validate_writes(monkeypatch):
    store = InMemoryStore()
    mine = UserPreferenceStore(store, 1)
    theirs = UserPreferenceStore(store, 2)
    tools = {tool.name: tool for tool in build_user_preference_tools(mine)}
    save = tools["save_user_preference"]
    assert "user_id" not in save.get_input_schema().model_fields
    result = await save.ainvoke({"key": _KEY, "content": _RULE})
    assert result["effective"] == "next_turn"
    assert await theirs.get(_KEY) is None

    get = tools["get_user_preferences"]
    assert (await get.ainvoke({"key": _KEY}))["status"] == "unavailable"
    context = turn_context(session=SimpleNamespace(user_id=1))
    monkeypatch.setattr("ai_coding_harness.tools.user_preferences.current_turn", lambda: context)
    assert _RULE in await context.preferences.load(store, 1)
    assert (await get.ainvoke({"key": _KEY}))["status"] == "already_loaded"
    assert all(field.description for tool in tools.values() for field in tool.args_schema.model_fields.values())
    assert "error" in await save.ainvoke({"key": "../2/preference.md", "content": _RULE})
    assert "error" in await save.ainvoke({"key": _KEY, "content": "\nA\nB"})
    monkeypatch.setattr(
        "ai_coding_harness.tools.user_preferences.get_redact_terms",
        lambda: ("known-secret-example",),
    )
    rejected = await save.ainvoke({"key": _KEY, "content": "known-secret-example"})
    assert "error" in rejected and "known-secret-example" not in str(rejected)
    assert (await mine.get(_KEY)).content == _RULE

    delete = tools["delete_user_preference"]
    assert (await delete.ainvoke({"key": _KEY}))["deleted"] is True
    assert (await get.ainvoke({}))["entries"] == []


async def test_markdown_full_view_and_bounded_snapshot():
    preferences = UserPreferenceStore(InMemoryStore(), 1)
    for i in range(101):
        await preferences.save(f"git.rule_{i:03}", f"第 {i:03} 条规则。" + "补充说明。" * 15)

    entries = await preferences.list()
    assert len(entries) == 101
    assert "第 100 条规则" in render_preferences(entries)
    snapshot = await turn_context().preferences.load(preferences.store, 1)
    body, directory = snapshot.split("\n\n未加载的 key:\n")
    assert len(body) <= PREFERENCE_CONTEXT_MAX_CHARS < len(snapshot)
    assert "第 100 条规则" not in body
    for entry in entries:
        assert (f"{entry.key}:\n{entry.content}" in body) != (entry.key in directory.splitlines())


async def test_priority_and_overflow_use_one_account_snapshot(monkeypatch):
    store = InMemoryStore()
    mine = UserPreferenceStore(store, 1)
    other = UserPreferenceStore(store, 2)
    await store.aput(mine.namespace, "git.a", {"content": "旧条目", "updated_at": "old"})
    assert not (await mine.get("git.a")).common
    tools = {t.name: t for t in build_user_preference_tools(mine)}
    save = tools["save_user_preference"]
    get = tools["get_user_preferences"]
    for i in range(8):
        await mine.save(f"git.rule_{i}", str(i) * 400)
    await save.ainvoke({"key": "git.z", "content": "常用", "common": True})
    await save.ainvoke({"key": "git.z", "content": "继续常用"})
    await mine.save("git.y", "剩余预算能装下")
    await mine.save(LEGACY_PLAN_REVISION_KEY, "true")
    context = turn_context(session=SimpleNamespace(user_id=1))
    monkeypatch.setattr("ai_coding_harness.tools.user_preferences.current_turn", lambda: context)
    snapshot = await context.preferences.load(store, 1)
    assert snapshot.startswith("git.z:\n继续常用\ngit.a:\n旧条目")
    assert "git.y:\n剩余预算能装下" in snapshot and LEGACY_PLAN_REVISION_KEY not in snapshot
    unread = [f"git.rule_{i}" for i in range(4, 8)]
    assert (await get.ainvoke({})) == {"status": "directory", "keys": unread, "entries": []}
    assert (await get.ainvoke({"key": "git.z"}))["status"] == "already_loaded"
    assert (await get.ainvoke({"key": "git.guess"}))["status"] == "unknown"
    assert (await get.ainvoke({"key": LEGACY_PLAN_REVISION_KEY}))["status"] == "unknown"
    assert (await build_user_preference_tools(other)[0].ainvoke({"key": unread[0]}))["status"] == "unavailable"
    await mine.save(unread[0], "新版本")
    results = await asyncio.gather(*(get.ainvoke({"key": unread[0]}) for _ in range(2)))
    assert sorted(r["status"] for r in results) == ["already_loaded", "read"]
    assert [e["content"] for r in results for e in r["entries"]] == ["4" * 400]
    assert (await get.ainvoke({}))["keys"] == unread[1:]
    assert (await context.preferences.load(store, 1)).endswith("\n".join(unread[1:]))
    await save.ainvoke({"key": "git.z", "content": "改普通", "common": False})
    fresh = await turn_context().preferences.load(store, 1)
    assert fresh.startswith("git.a:") and "新版本" in fresh


async def test_markdown_endpoint_reads_only_current_account():
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(AuthMiddleware)
    app.state.settings = SimpleNamespace(auth_session_cookie="session")
    app.state.store = InMemoryStore()
    principals = {
        "member": SimpleNamespace(user=SimpleNamespace(id=1, role="user", must_change_password=False)),
        "admin": SimpleNamespace(user=SimpleNamespace(id=2, role="admin", must_change_password=False)),
    }
    app.state.auth_service = SimpleNamespace(resolve_cookie=AsyncMock(side_effect=principals.get))
    await UserPreferenceStore(app.state.store, 1).save(_KEY, _RULE)
    await UserPreferenceStore(app.state.store, 2).save(_KEY, "管理员自己的分支规则。")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/users/me/preferences")).status_code == 401
        member = {"Cookie": "session=member"}
        assert (await client.get("/users", headers=member)).status_code == 403
        document = await client.get("/users/me/preferences?user_id=2", headers=member)
        assert document.status_code == 200
        assert document.headers["content-type"].startswith("text/markdown")
        assert "no-store" in document.headers["cache-control"]
        assert _RULE in document.text
        assert _KEY not in document.text and "管理员自己的分支规则" not in document.text

        admin = {"Cookie": "session=admin"}
        document = await client.get("/users/me/preferences?user_id=1", headers=admin)
        assert "管理员自己的分支规则" in document.text and _RULE not in document.text
        assert (await client.get("/users/1/preferences", headers=admin)).status_code == 404


async def test_preference_cache_shared_concurrently_and_refreshed_next_turn(monkeypatch):
    store = InMemoryStore()
    preferences = UserPreferenceStore(store, 1)
    await preferences.save(_KEY, _RULE)
    await UserPreferenceStore(store, 2).save(_KEY, "another account")
    search = AsyncMock(wraps=store.asearch)
    monkeypatch.setattr(type(store), "asearch", search)
    context = turn_context(session=SimpleNamespace(user_id=1))
    first, child = await asyncio.gather(*(context.preferences.load(store, 1) for _ in range(2)))
    assert first == child and _RULE in first
    await preferences.save(_KEY, _NEW_RULE)
    await preferences.save(LEGACY_PLAN_REVISION_KEY, "false")
    assert await context.preferences.load(store, 1) == first
    search.assert_awaited_once()
    second = await turn_context().preferences.load(store, 1)
    assert _NEW_RULE in second and _RULE not in second
    assert LEGACY_PLAN_REVISION_KEY not in second and "修订版" not in second
    other = await turn_context().preferences.load(store, 2)
    assert "another account" in other and _NEW_RULE not in other


async def test_preference_load_failure_is_cached_only_for_current_turn(monkeypatch):
    lookup = AsyncMock(side_effect=[RuntimeError("unavailable"), []])
    monkeypatch.setattr(UserPreferenceStore, "list", lookup)
    store = InMemoryStore()
    context = turn_context()
    assert await context.preferences.load(store, None) is None
    assert await context.preferences.load(None, 1) is None
    for _ in range(2):
        assert "get_user_preferences" in await context.preferences.load(store, 1)
    lookup.assert_awaited_once()
    assert (await turn_context().preferences.load(store, 1)).endswith("未加载的 key:\n（无）")


def test_all_roles_receive_tools_only_for_identified_sessions(monkeypatch):
    monkeypatch.setattr(manager_module, "build_agent", lambda **kwargs: kwargs)
    manager = manager_module.SessionManager(
        settings=Settings(_env_file=None),
        model_for=lambda _role: None,
        fallback_for=lambda _role: None,
        web_search_tool=None,
        store=InMemoryStore(),
        checkpointer=None,
        database=None,
    )
    runtime = SimpleNamespace(backend=None, sandbox=None)
    session = single_repo_session(db_id=1, public_id="session-1", user_id=1, repo=RepoSpec(owner="o", repo="r", platform=Platform.GITHUB),)
    for intent in ("qa", "plan", "coding"):
        assembly = manager.get_agent(runtime, session, profile_for(intent))
        assert _TOOL_NAMES <= {tool.name for tool in assembly["tools"] if tool is not None}
        if intent == "coding":
            assert {agent["name"] for agent in assembly["subagents"]} == {
                "planner", "coder", "reviewer",
            }
            for agent in assembly["subagents"]:
                assert _TOOL_NAMES <= {tool.name for tool in agent["tools"] if tool is not None}

    session.user_id = None
    assembly = manager.get_agent(runtime, session, profile_for("coding"))
    for agent in [assembly, *assembly["subagents"]]:
        assert _TOOL_NAMES.isdisjoint({tool.name for tool in agent["tools"] if tool is not None})

def test_credential_execute_is_registered_for_qa_coder_and_coding_main(monkeypatch):
    from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend

    monkeypatch.setattr(manager_module, "build_agent", lambda **kwargs: kwargs)
    manager = manager_module.SessionManager(
        settings=Settings(_env_file=None, context_summary_enabled=False),
        model_for=lambda _role: None,
        fallback_for=lambda _role: None,
        web_search_tool=None,
        store=InMemoryStore(),
        checkpointer=None,
        database=None,
    )
    runtime = SimpleNamespace(backend=SimpleNamespace(default=OpenSandboxBackend(None)), sandbox=None)
    session = single_repo_session(db_id=1, public_id="session-1", user_id=1, request_actor_id=1, repo=RepoSpec(owner="o", repo="r", platform=Platform.GITHUB),)

    def credential_tool(agent):
        return next((tool for tool in agent["tools"] if getattr(tool, "name", None) == "execute"), None)

    for intent in ("qa", "coding", "plan", "review"):
        assembly = manager.get_agent(runtime, session, profile_for(intent))
        main_tool = credential_tool(assembly)
        assert (main_tool is not None) == (intent in {"qa", "coding"})
        if main_tool is not None:
            assert "required_env" in main_tool.args
        assert {agent["name"] for agent in assembly["subagents"] if credential_tool(agent)} == (
            {"coder"} if intent == "coding" else set()
        )

    session.request_actor_id = 2
    assert credential_tool(manager.get_agent(runtime, session, profile_for("qa"))) is None
