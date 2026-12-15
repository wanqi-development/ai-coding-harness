"""Regression coverage for account isolation, atomic writes, and per-turn snapshots."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from fastapi import FastAPI
from langgraph.store.memory import InMemoryStore
from langgraph.store.postgres.aio import AsyncPostgresStore

from ai_coding_harness.agent.profiles import profile_for
from ai_coding_harness.agent.turn_state import TurnState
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
from ai_coding_harness.server.turn.runner import TurnExecutor
from ai_coding_harness.session import manager as manager_module
from ai_coding_harness.tools.user_preferences import build_user_preference_tools
from tests.postgres_database import postgres_dsn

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
    assert (await get.ainvoke({"key": _KEY}))["entries"] == [
        {"key": _KEY, "content": _RULE, "updated_at": result["updated_at"]}
    ]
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
    snapshot = render_preferences(entries, max_chars=PREFERENCE_CONTEXT_MAX_CHARS)
    assert len(snapshot) <= PREFERENCE_CONTEXT_MAX_CHARS
    assert "get_user_preferences" in snapshot
    assert "第 100 条规则" not in snapshot and "## 需求协作" not in snapshot
    assert all(line.endswith("。") for line in snapshot.splitlines() if line.startswith("- "))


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


async def test_runner_reloads_next_turn_across_repositories():
    store = InMemoryStore()
    preferences = UserPreferenceStore(store, 1)
    await preferences.save(_KEY, _RULE)
    snapshots = []

    async def stream(*args, config, **kwargs):
        state = config["configurable"]["turn_state"]
        snapshots.append(state.user_preferences)
        await preferences.save(_KEY, _NEW_RULE)
        await preferences.save(LEGACY_PLAN_REVISION_KEY, "false")
        assert state.user_preferences == snapshots[-1]
        return aiter_empty()

    async def aiter_empty():
        for item in ():
            yield item

    runner = TurnExecutor(
        manager=SimpleNamespace(
            store=store,
            get_agent=lambda *_args: SimpleNamespace(astream_events=stream),
            thread_id=lambda session: session.public_id,
        ),
        settings=SimpleNamespace(agent_recursion_limit=10),
        approvals=SimpleNamespace(),
        changes=SimpleNamespace(),
        clarifications=SimpleNamespace(),
        usage=SimpleNamespace(snapshot=Mock(return_value={}), log_cost=Mock()),
        records=SimpleNamespace(record=AsyncMock()),
    )

    for repo in ("first", "second"):
        session = SimpleNamespace(public_id=repo, user_id=1, repo=repo)
        async for _ in runner.execute(session, None, "继续", "qa", (), state=TurnState()):
            pass

    assert _RULE in snapshots[0] and _NEW_RULE not in snapshots[0]
    assert _NEW_RULE in snapshots[1] and _RULE not in snapshots[1]
    assert LEGACY_PLAN_REVISION_KEY not in snapshots[1] and "修订版" not in snapshots[1]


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
    session = SimpleNamespace(
        db_id=1, public_id="session-1", user_id=1,
        repo=RepoSpec(owner="o", repo="r", platform=Platform.GITHUB),
        repo_url="https://github.com/o/r.git",
    )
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
    session = SimpleNamespace(
        db_id=1, public_id="session-1", user_id=1, request_actor_id=1,
        repo=RepoSpec(owner="o", repo="r", platform=Platform.GITHUB),
        repo_url="https://github.com/o/r.git",
    )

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
