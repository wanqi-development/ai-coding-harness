import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain_core.messages import AIMessage
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from ai_coding_harness.backends.composite import build_composite_backend
from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.command_environment import (
    EnvironmentScope,
    environment_cipher,
    save_variable,
)
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.db.models import RegisteredRepository, User
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.observability.logging import _TraceIdFilter
from ai_coding_harness.sandbox.client import SandboxClient
from ai_coding_harness.sandbox.types import CommandResult
from ai_coding_harness.tools.command_execute import (
    build_execute_tool,
    build_invalidate_task_env_tool,
)
from tests.fake_redis import FakeRedis
from tests.postgres_database import PostgresTestDatabase, postgres_url


@pytest.mark.asyncio
async def test_coder_execute_resolves_bound_repository_and_redacts_sdk_output(tmp_path, caplog):
    settings = Settings(
        _env_file=None, command_env_encryption_key="23" * 32,
        database_url=postgres_url(),
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    repo_secret = "repository-specific-value"
    session_secret = "session-specific-value"
    web_secret = "session-web-specific-value"
    short_secret = "x7"
    multiline_secret = "first line of key\nsecond line of key"

    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            session = await dao.create_session(db, public_id=uuid4(), user_id=1)
            separate = await dao.create_session(db, public_id=uuid4(), user_id=1)
            for session_id, name, _ in (
                (session.id, "backend", True), (session.id, "web", False), (separate.id, "other", True),
            ):
                await add_binding(db, session_id=session_id, platform="github", owner="team", name=name,
                                  url=f"https://github.com/team/{name}")
            primary, web = await list_bindings(db, session.id)
            foreign, = await list_bindings(db, separate.id)
            db.add_all([RegisteredRepository(user_id=1, repository_id=b.repository_id, url=b.url,
                                             display_name=b.full_name) for b in (primary, web)])
            await db.flush()
            cipher = environment_cipher(settings)
            session_scope = EnvironmentScope(user_id=1, session_id=session.id)
            repo_scope = EnvironmentScope(user_id=1, repository_id=web.repository_id)
            primary_scope = EnvironmentScope(user_id=1, repository_id=primary.repository_id)
            for scope, name, secret in (
                (primary_scope, "TEST_TOKEN", "wrong-repo-value"),
                (session_scope, "TEST_TOKEN", session_secret),
                (repo_scope, "TEST_TOKEN", repo_secret),
                (EnvironmentScope(user_id=1, session_id=session.id, session_repository_id=web.id),
                 "TEST_TOKEN", web_secret),
                (repo_scope, "SETTINGS_ONLY", repo_secret),
                (session_scope, "PIN", short_secret),
                (session_scope, "MULTILINE", multiline_secret),
                (repo_scope, "UNREQUESTED", "include-only-requested-values"),
            ):
                await save_variable(db, scope, cipher=cipher, name=name, value=secret, description="")

        calls = []
        sdk_log = logging.getLogger("opensandbox.adapters.command_adapter")

        async def run(command, *, opts):
            calls.append((command, opts.working_directory, opts.envs))
            if command == "false":
                try:
                    raise RuntimeError(f"SDK failed: {json.dumps(opts.envs)}")
                except RuntimeError:
                    sdk_log.exception("Remote error echoed %s", opts.envs)
                    raise
            values = opts.envs or {}
            return SimpleNamespace(
                logs=SimpleNamespace(
                    stdout=[SimpleNamespace(text=f"stdout {values.get('TEST_TOKEN', '')}")],
                    stderr=[SimpleNamespace(text=f"stderr {values.get('PIN', '')}")],
                ),
                exit_code=0, text="",
            )

        sandbox = SandboxClient(SimpleNamespace(commands=SimpleNamespace(run=run)))
        default = OpenSandboxBackend(sandbox, cwd="/worktree/web")
        backend = build_composite_backend(default, None)
        filesystem = FilesystemMiddleware(backend=backend)

        def node(binding_id):
            tool = build_execute_tool(
                backend=backend, sandbox_backend=default, database=database, settings=settings,
                session_id=session.id, user_id=1, session_repo_id=binding_id, cwd="/worktree/web",
            )
            # Same ordering as LangChain's agent factory, where the supplied execute follows middleware tools.
            tool_node = ToolNode([*filesystem.tools, tool])
            return StateGraph(MessagesState).add_node("tools", tool_node).add_edge(START, "tools").compile()

        async def invoke(tool_node, command, **params):
            message = AIMessage(content="", tool_calls=[{
                "name": "execute", "id": "call-execute", "args": {"command": command, **params},
            }])
            result = await tool_node.ainvoke({"messages": [message]})
            return result["messages"][-1]

        tools = node(web.id)
        response = await invoke(tools, "pytest", required_env=["TEST_TOKEN", "PIN", "TEST_TOKEN"])
        assert response.status == "success"
        assert response.artifact == {"exit_code": 0}
        assert calls == [("pytest", "/worktree/web", {"TEST_TOKEN": web_secret, "PIN": short_secret})]
        assert response.content.count("[已脱敏]") == 2
        assert web_secret not in response.content and short_secret not in response.content

        missing = await invoke(tools, "pytest", required_env=["MISSING"])
        assert missing.status == "error" and "MISSING" in missing.content
        assert missing.artifact is None
        invalid = await invoke(node(foreign.id), "pytest", required_env=["TEST_TOKEN"])
        assert invalid.status == "error"
        assert len(calls) == 1

        await invoke(tools, "pytest")
        assert calls[-1] == ("pytest", "/worktree/web", None)
        unbound = await invoke(node(None), "pytest", required_env=["TEST_TOKEN"])
        assert unbound.status == "error"
        assert len(calls) == 2
        await invoke(node(primary.id), "pytest", required_env=["TEST_TOKEN"])
        assert calls[-1][2] == {"TEST_TOKEN": session_secret}
        await invoke(tools, "pytest", required_env=["SETTINGS_ONLY"])
        assert calls[-1][2] == {"SETTINGS_ONLY": repo_secret}
        other_missing = await invoke(node(primary.id), "pytest", required_env=["SETTINGS_ONLY"])
        assert other_missing.status == "error"

        log_filter = _TraceIdFilter()
        caplog.handler.addFilter(log_filter)
        try:
            with pytest.raises(RuntimeError, match="SDK failed") as wrapped:
                await invoke(tools, "false", required_env=["TEST_TOKEN", "MULTILINE", "PIN"])
        finally:
            caplog.handler.removeFilter(log_filter)
        assert wrapped.value.__context__ is None
        assert "Remote error echoed" in caplog.text
        for value in (web_secret, short_secret, *multiline_secret.splitlines()):
            assert value not in str(wrapped.value)
            assert value not in caplog.text
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_same_execute_tool_uses_backend_from_current_turn_context():
    from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
    from ai_coding_harness.session.task_context import TaskContext
    from ai_coding_harness.session.workspace import Workspace

    initial_backend = SimpleNamespace(aexecute=AsyncMock(
        return_value=SimpleNamespace(output="stale", exit_code=0, truncated=False),
    ))
    bound_backend = SimpleNamespace(aexecute=AsyncMock(
        return_value=SimpleNamespace(output="current workspace", exit_code=0, truncated=False),
    ))
    session = SimpleNamespace(db_id=1, public_id="dynamic-execute", target_binding=None)
    turn = TurnContext(session, SimpleNamespace(backend=initial_backend, sandbox=None), TurnRequest())
    tool = build_execute_tool(
        backend=initial_backend, sandbox_backend=initial_backend, database=None,
        settings=Settings(_env_file=None), session_id=1, user_id=1,
        session_repo_id=None, cwd="/ai_coding/project",
    )
    graph = StateGraph(MessagesState).add_node("tools", ToolNode([tool])).add_edge(START, "tools").compile()

    async def invoke():
        result = await graph.ainvoke({"messages": [AIMessage(content="", tool_calls=[{
            "name": "execute", "id": "dynamic-call", "args": {"command": "pwd"},
        }])]}, context=turn)
        return result["messages"][-1]

    refused = await invoke()
    assert refused.status == "error" and "尚未绑定" in refused.content
    scoped = SimpleNamespace(db_id=1, public_id="dynamic-execute", target_binding=object())
    turn.bind_workspace(
        scoped,
        Workspace(None, bound_backend, TaskContext(1, 8, "/ai_coding/project/repos/repo-8", task_id=31)),
    )
    result = await invoke()
    assert "current workspace" in result.content
    initial_backend.aexecute.assert_not_awaited()
    bound_backend.aexecute.assert_awaited_once_with("pwd")


@pytest.mark.asyncio
async def test_invalidate_task_env_is_scoped_idempotent_and_preserves_ttl(tmp_path):
    settings = Settings(
        _env_file=None, command_env_encryption_key="23" * 32, task_credential_ttl_seconds=60,
        database_url=postgres_url(),
    )
    database = PostgresTestDatabase(settings)
    await database.prepare()
    redis = FakeRedis()
    credentials = TemporaryCredentials(redis, settings)
    try:
        async with database.session() as db:
            db.add(User(id=1, username="owner"))
            await db.flush()
            session = await dao.create_session(db, public_id=uuid4(), user_id=1)
            other_session = await dao.create_session(db, public_id=uuid4(), user_id=1)
            for session_id, name, _ in (
                (session.id, "api", True), (session.id, "web", False), (other_session.id, "web", True),
            ):
                await add_binding(db, session_id=session_id, platform="github", owner="team", name=name,
                                  url=f"https://github.com/team/{name}")
            primary, web = await list_bindings(db, session.id)
            other_web, = await list_bindings(db, other_session.id)
            from ai_coding_harness.session.context import Session
            owner = Session(str(session.public_id), session.id, user_id=1, repositories={web.id: web})
            current = await dao.create_work_task(db, session=owner, session_repo_id=web.id, title="Current", requirement_summary="Current")
            another = await dao.create_work_task(db, session=owner, session_repo_id=web.id, title="Another", requirement_summary="Another")
            await save_variable(
                db, EnvironmentScope(user_id=1, session_id=session.id, session_repository_id=web.id),
                cipher=environment_cipher(settings), name="API_TOKEN", value="session-fallback", description="",
            )

        target_key = credentials.task_key(1, session.id, web.repository_id, current.id)
        unrelated_keys = (
            credentials.task_key(1, session.id, primary.repository_id, current.id),
            credentials.task_key(1, session.id, web.repository_id, another.id),
            credentials.task_key(1, other_session.id, other_web.repository_id, current.id),
        )
        await credentials.update_task(target_key, {"API_TOKEN": "temporary-token", "KEEP": "keep-value"})
        for key in unrelated_keys:
            await credentials.update_task(key, {"API_TOKEN": "untouched"})
        redis.advance(45)

        sandbox = SimpleNamespace(run=AsyncMock(return_value=CommandResult(0, "ok", "", "")))
        backend = OpenSandboxBackend(sandbox, cwd="/worktree/web")

        def graph(session_repo_id):
            scope = {
                "database": database, "session_id": session.id, "user_id": 1,
                "session_repo_id": session_repo_id, "temporary_credentials": credentials,
            }
            tools = [
                build_invalidate_task_env_tool(**scope),
                build_execute_tool(**scope, settings=settings, backend=backend,
                                   sandbox_backend=backend, cwd="/worktree/web"),
            ]
            return StateGraph(MessagesState).add_node("tools", ToolNode(tools)).add_edge(START, "tools").compile()

        async def invoke(agent, tool_name, *, binding_id=web.id, **args):
            message = AIMessage(content="", tool_calls=[{
                "id": "command", "name": tool_name, "args": args,
            }])
            from ai_coding_harness.session.task_context import TaskContext
            from tests.turn_context import turn_context

            context = turn_context(
                task=TaskContext(session.id, binding_id, "/worktree/web", task_id=current.id),
                session=SimpleNamespace(db_id=session.id, user_id=1),
            )
            result = await agent.ainvoke({"messages": [message]}, context=context)
            return result["messages"][-1].content

        agent = graph(None)
        refused = await invoke(agent, "invalidateTaskEnv", binding_id=primary.id, name="API_TOKEN")
        assert "当前任务不属于" in refused
        refused = await invoke(agent, "invalidateTaskEnv", binding_id=other_web.id, name="API_TOKEN")
        assert "无法核验" in refused
        assert await credentials.read(target_key) == {"API_TOKEN": "temporary-token", "KEEP": "keep-value"}

        removed = await invoke(agent, "invalidateTaskEnv", name="API_TOKEN")
        duplicate = await invoke(agent, "invalidateTaskEnv", name="API_TOKEN")
        assert "已清除" in removed and "没有可清除" in duplicate
        assert "temporary-token" not in removed + duplicate
        assert await credentials.read(target_key) == {"KEEP": "keep-value"}
        for key in unrelated_keys:
            assert await credentials.read(key) == {"API_TOKEN": "untouched"}

        await invoke(agent, "execute", command="pytest", required_env=["API_TOKEN", "KEEP"])
        sandbox.run.assert_awaited_once()
        assert sandbox.run.await_args.kwargs["envs"] == {"API_TOKEN": "session-fallback", "KEEP": "keep-value"}

        redis.advance(14)
        assert await credentials.read(target_key) == {"KEEP": "keep-value"}
        redis.advance(2)
        assert await credentials.read(target_key) is None
    finally:
        await database.dispose()
