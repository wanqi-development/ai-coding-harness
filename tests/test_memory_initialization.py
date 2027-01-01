"""Exercise initialization with a real PostgreSQL state and isolated model/store inputs."""

import asyncio
import base64
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psycopg
import pytest
from langchain_core.messages import AIMessage
from langgraph.store.memory import InMemoryStore
from langgraph.store.postgres.aio import AsyncPostgresStore
from sqlalchemy import select

from ai_coding_harness.agent.middleware.memory import build_memory_middleware
from ai_coding_harness.agent.turn_context import TurnContext, TurnRequest
from ai_coding_harness.backends.composite import (
    MEMORIES_NAMESPACE,
    build_composite_backend,
    memory_store_key,
)
from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import SessionRepository, User, WorkTask
from ai_coding_harness.server.memory_draft import generate_documents
from ai_coding_harness.server.memory_snapshot import MemorySnapshot, read_snapshot
from ai_coding_harness.server.repository_memory import RepositoryMemoryService
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from tests.memory_generation import DocumentClient
from tests.postgres_database import postgres_dsn
from tests.test_work_tasks import _database

COMMIT = "a" * 40
BLOB = "b" * 40
MERGE = "c" * 40


def response():
    return {
        "profile": {"source_paths": ["app.py"], "content": "- **技术栈**：Python"},
        "directory": {"source_paths": ["app.py"], "content": "app.py 是启动入口"},
        "overview": {"source_paths": ["app.py"], "content": "框架调用模块"},
        "modules": {"source_paths": ["app.py"], "content": "示例"},
        "documents": [
            {"source_paths": ["app.py"], "content": "示例", "kind": "feature", "slug": "login", "domain": "users"},
            {"source_paths": ["app.py"], "content": "示例", "kind": "domain", "slug": "users"},
        ],
    }


def reply(data):
    return AIMessage(content=json.dumps(data, ensure_ascii=False))


@pytest.fixture
async def env(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, user_id):
        session = db.owner
        repo = session.repo
        settings = Settings(_env_file=None, gitee_base_branch="main")
        async def get_branch(*, branch, **kwargs):
            return {"name": branch, "commit": {"sha": COMMIT}}

        remote = SimpleNamespace(get_branch=get_branch)
        monkeypatch.setattr("ai_coding_harness.server.repository_memory._platform_client", lambda *_: remote)
        store = InMemoryStore()
        key = memory_store_key(repo.platform.value, repo.owner, repo.repo)
        sandbox = Mock()

        async def run(cmd, **kwargs):
            if "ls-tree" in cmd:
                assert COMMIT in cmd
                out = "\n".join(f"100644 blob {BLOB}\t{x}" for x in ("app.py", ".env", "credentials.py"))
            elif "cat-file" in cmd:
                assert f"\n{BLOB}\nBLOBS" in cmd
                data = b"ok" if " scan <<'BLOBS'" in cmd else b"print('hello')"
                out = BLOB + ":" + base64.b64encode(data).decode()
            else:
                raise AssertionError(cmd)
            return SimpleNamespace(stdout=out, exit_code=0)

        sandbox.run = AsyncMock(side_effect=run)
        runtime = Workspace(sandbox, build_composite_backend(Mock(), store),
                            TaskContext(session.db_id, db.binding_id, "/test", operation="verify"))
        workspaces = Mock(resolve_repository_base=AsyncMock(return_value=("main", COMMIT)))
        model = Mock(ainvoke=AsyncMock(return_value=reply(response())))
        client = DocumentClient(model)
        service = RepositoryMemoryService(
            database=db, store=store, workspaces=workspaces, model_for=Mock(return_value=client),
            settings_for=lambda s: settings,
        )
        yield SimpleNamespace(
            db=db, service=service, settings=settings, store=store, session=session, runtime=runtime,
            key=key, rid=session.target_binding.repository_id, model=model, client=client, user_id=user_id,
        )


async def test_bound_first_use_injects_memory_without_work_task(env):
    async with env.db.session() as db:
        pull = await dao.upsert_pull_request(
            db, platform="gitee", owner="OWNER", repo="REPO", number=13, state="merged",
            source="external", base_ref="main", merge_commit_sha=MERGE,
        )
        assert pull.id == 1
    old_history = env.key.replace("index.md", "history/changes.md")
    await env.store.aput(MEMORIES_NAMESPACE, old_history, {"content": "manual history"})
    await env.store.aput(MEMORIES_NAMESPACE, env.key, {"content": "legacy"})
    middleware = build_memory_middleware(
        env.settings, env.session.repo, env.runtime.backend, form="qa", dynamic=True,
        service=env.service, model_role="qa",
    )
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    request = SimpleNamespace(runtime=SimpleNamespace(context=turn), system_message=None,
                              override=lambda system_message: system_message)
    for _ in range(2):
        result = await middleware.awrap_model_call(request, AsyncMock(side_effect=lambda m: m.content))
        assert "Python" in result and "features/login.md" in result
    assert [e["repository_id"] for e in turn.events.drain() if e["type"] == "memory_changed"] == [env.rid]
    assert turn.runtime is env.runtime and turn.task.task_id is None
    assert await env.service.ensure_initialized(env.session, env.runtime, "plan") == "ready"
    env.service.model_for.assert_called_once_with("qa", env.user_id)
    env.model.ainvoke.assert_awaited_once()
    messages = env.model.ainvoke.await_args.args[0]
    assert len(messages) == 2 and "credentials.py" not in messages[1].content
    assert (await env.store.aget(MEMORIES_NAMESPACE, old_history)).value["content"] == "manual history"
    assert (await env.store.aget(("memory_backups", "1"), env.key)).value["content"] == "legacy"
    domain = await env.store.aget(MEMORIES_NAMESPACE, env.key.replace("index.md", "domains/users.md"))
    assert "features/login.md" in domain.value["content"] and COMMIT in domain.value["content"]
    async with env.db.session() as db:
        state = await dao.get_memory_state(db, repository_id=env.rid)
        assert state.status == "ready" and state.commit_sha == COMMIT
        assert (await db.get(type(pull), pull.id)).state == "merged"
        assert not await db.scalar(select(WorkTask.id))


async def test_failure_keeps_old_documents_and_next_turn_retries(env):
    await env.store.aput(MEMORIES_NAMESPACE, env.key, {"content": "manual"})
    broken = response()
    broken["documents"][-1]["source_paths"] = ["lie.py"]
    still_invalid = reply({"action": "patch_plan", "patches": [{
        "op": "replace", "path": "/documents/domain/users/source_paths", "value": ["lie.py"],
    }]})
    env.model.ainvoke.side_effect = [reply(broken), still_invalid, still_invalid, reply(response())]
    assert await env.service.ensure_initialized(env.session, env.runtime, "plan") == "unavailable"
    assert env.model.ainvoke.await_count == 3
    for attempt, call in enumerate(env.model.ainvoke.await_args_list[1:], 1):
        correction = json.loads(call.args[0][1].content)["context"]["correction"]
        assert correction["attempt"] == attempt
        assert correction["allowed"] == {"/documents/domain/users/source_paths": "replace"}
    assert (await env.store.aget(MEMORIES_NAMESPACE, env.key)).value["content"] == "manual"
    async with env.db.session() as db:
        state = await dao.get_memory_state(db, repository_id=env.rid)
        assert state.status == "failed" and not state.commit_sha
    assert await env.service._initialize(env.session, env.runtime, "qa") == "ready"


async def test_concurrent_turns_only_generate_once(env):
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def invoke(*args, **kwargs):
        entered.set()
        await finish.wait()
        return reply(response())

    env.model.ainvoke.side_effect = invoke
    first = asyncio.create_task(env.service._initialize(env.session, env.runtime, "orchestrate"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        assert await env.service.ensure_initialized(env.session, env.runtime, "qa") == "busy"
    finally:
        finish.set()
    assert await first == "ready"
    env.model.ainvoke.assert_awaited_once()


async def test_branch_conflict_never_injects_another_users_memory(env):
    async with env.db.session() as db:
        other = User(username="other")
        db.add(other)
        await db.flush()
        await dao.ensure_memory_base(db, repository_id=env.rid, user_id=other.id, base_ref="dev")
    await env.store.aput(MEMORIES_NAMESPACE, env.key, {"content": "other branch"})
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    request = SimpleNamespace(runtime=SimpleNamespace(context=turn), system_message=None,
                              override=lambda system_message: system_message)
    middleware = build_memory_middleware(
        env.settings, env.session.repo, env.runtime.backend, dynamic=True, service=env.service,
    )
    text = await middleware.awrap_model_call(request, AsyncMock(side_effect=lambda m: m.content))
    assert "基准不一致" in text and "other branch" not in text
    env.service.workspaces.resolve_repository_base.assert_not_awaited()
    env.model.ainvoke.assert_not_awaited()


async def test_removed_repository_cannot_publish_after_generation(env):
    async def revoke(*args, **kwargs):
        async with env.db.session() as db:
            await db.delete(await db.get(SessionRepository, env.db.binding_id))
        return reply(response())

    env.model.ainvoke.side_effect = revoke
    assert await env.service.ensure_initialized(env.session, env.runtime, "qa") == "unavailable"
    assert await env.store.aget(MEMORIES_NAMESPACE, env.key) is None
    async with env.db.session() as db:
        assert (await dao.get_memory_state(db, repository_id=env.rid)).status == "failed"


async def test_timeout_releases_initialization_claim(env):
    async def wait(*args, **kwargs):
        await asyncio.Event().wait()

    env.model.ainvoke.side_effect = wait
    env.settings.memory_initial_timeout_seconds = 1
    assert await env.service.ensure_initialized(env.session, env.runtime, "qa") == "unavailable"
    async with env.db.session() as db:
        assert (await dao.get_memory_state(db, repository_id=env.rid)).status == "failed"
    assert await env.store.aget(MEMORIES_NAMESPACE, env.key) is None


async def test_unbound_and_review_only_calls_do_not_initialize(env):
    turn = TurnContext(env.session, env.runtime, TurnRequest())
    request = SimpleNamespace(runtime=SimpleNamespace(context=turn), system_message=None)
    for role in ("reviewer", "planner"):
        middleware = build_memory_middleware(
            env.settings, env.session.repo, env.runtime.backend, role=role,
            dynamic=True, service=env.service,
        )
        if role != "reviewer":
            turn.runtime = SimpleNamespace()
        await middleware.awrap_model_call(request, AsyncMock(return_value=None))
    env.service.model_for.assert_not_called()
    env.runtime.sandbox.run.assert_not_called()


async def test_file_selection_is_limited_to_safe_tree_entries():
    listing = "\n".join(
        [f"100644 blob {BLOB}\tapp{i}.py" for i in range(81)]
        + [f"120000 blob {BLOB}\tlink.py", f"100644 blob {BLOB}\t.env"]
    )
    run = AsyncMock(side_effect=[
        SimpleNamespace(stdout=listing, exit_code=0),
        SimpleNamespace(stdout=f"{BLOB}:b2s=", exit_code=0),
    ])
    model = Mock(ainvoke=AsyncMock(return_value=reply({"paths": ["link.py"]})))
    with pytest.raises(ValueError, match="不在仓库快照"):
        await read_snapshot(SimpleNamespace(run=run), ".", COMMIT, model, ())
    assert run.await_count == 2
    # All 81 allowed names share one immutable object. Inspect it only once.
    assert run.await_args.args[0].endswith(f"\n{BLOB}\nBLOBS")
    prompt = model.ainvoke.await_args.args[0][1].content
    assert ".env" not in prompt and "link.py" not in prompt


async def test_small_draft_uses_named_fields_and_preserves_extra_architecture():
    data = response()
    data["profile"].update(kind="architecture", slug="overview")
    data["directory"].update(slug="modules")
    data["overview"].update(title="模块目录", slug="modules")
    data["modules"].update(title="架构概览", kind="profile")
    data["documents"].append({**data["modules"], "kind": "architecture", "slug": "decisions", "content": "取舍"})
    model = Mock(ainvoke=AsyncMock(return_value=reply(dict(reversed(data.items())))))
    docs = await generate_documents(model, MemorySnapshot(COMMIT, ("app.py",), {"app.py": "hello"}), ())
    model.ainvoke.assert_awaited_once()
    assert {(doc.kind, doc.slug): doc.content for doc in docs} == {
        ("profile", ""): "- **技术栈**：Python",
        ("directory", ""): "app.py 是启动入口",
        ("architecture", "overview"): "框架调用模块",
        ("architecture", "modules"): "示例",
        ("architecture", "decisions"): "取舍",
        ("feature", "login"): "示例",
        ("domain", "users"): "示例",
    }


@pytest.mark.parametrize("invalid", [
    {"content": "   "}, {"source_paths": []}, {"source_paths": ["outside.py"]}, {"unknown": "extra"},
])
async def test_fixed_fields_still_require_valid_content_and_evidence(invalid):
    data = response()
    data["overview"].update(invalid)
    with pytest.raises(ValueError):
        await generate_documents(
            Mock(ainvoke=AsyncMock(return_value=reply(data))),
            MemorySnapshot(COMMIT, ("app.py",), {"app.py": "hello"}), (),
        )


@pytest.mark.parametrize("issue", ["domain", "path", "secret", "incomplete"])
async def test_reject_unsupported_or_unsafe_drafts(issue):
    data = response()
    docs = data["documents"]
    if issue == "domain":
        docs.pop()
    elif issue == "path":
        docs[-1]["slug"] = "../outside"
    elif issue == "secret":
        data["profile"]["content"] = "example-sensitive-token"
    else:
        data.pop("profile")
    with pytest.raises(ValueError):
        await generate_documents(
            Mock(ainvoke=AsyncMock(return_value=reply(data))),
            MemorySnapshot(COMMIT, ("app.py",), {"app.py": "hello"}), ("example-sensitive-token",),
        )


async def test_same_database_commit_and_rollback(env, monkeypatch):
    from ai_coding_harness.server import repository_memory

    async with await psycopg.AsyncConnection.connect(postgres_dsn(), autocommit=True) as connection:
        store = AsyncPostgresStore(connection)
        await store.setup()
        env.service.store = store
        settings = env.settings.model_copy(update={"database_url": None})
        env.service.settings_for = lambda s: settings
        await store.aput(MEMORIES_NAMESPACE, env.key, {"content": "existing"})
        publish = repository_memory.publish_documents

        async def abort_after_flush(*args):
            await publish(*args)
            raise RuntimeError("simulate failure before DB commit")

        with monkeypatch.context() as patch:
            patch.setattr(repository_memory, "publish_documents", abort_after_flush)
            with pytest.raises(RuntimeError, match="simulate failure"):
                await env.service._initialize(env.session, env.runtime, "qa")
        assert (await store.aget(MEMORIES_NAMESPACE, env.key)).value["content"] == "existing"
        assert await store.aget(MEMORIES_NAMESPACE, env.key.replace("index.md", "features/login.md")) is None
        async with env.db.session() as db:
            assert (await dao.get_memory_state(db, repository_id=env.rid)).status == "failed"
        assert await env.service._initialize(env.session, env.runtime, "qa") == "ready"
        assert "Python" in (await store.aget(MEMORIES_NAMESPACE, env.key)).value["content"]


async def test_git_snapshot_ignores_dirty_worktree_and_redacts_credentials(tmp_path):
    git = shutil.which("git")
    if not git:
        pytest.skip("git unavailable")
    git_sh = Path(git).resolve().parent.parent / "bin" / "sh.exe"
    shell = shutil.which("sh") or (str(git_sh) if git_sh.is_file() else None)
    if not shell:
        pytest.skip("POSIX shell unavailable")

    def run(*args):
        return subprocess.check_output([git, *args], cwd=tmp_path, text=True).strip()

    run("init", "-q", "-b", "main")
    for name in ("app.py", ".env", "token.yaml", "credentials.py"):
        (tmp_path / name).write_text("committed test-credential", encoding="utf-8")
    run("add", "-f", ".")
    run("-c", "user.name=Tester", "-c", "user.email=test@example.org",
        "-c", "commit.gpgsign=false", "commit", "-qm", "test")
    (tmp_path / "app.py").write_text("local draft", encoding="utf-8")

    async def execute(script, **kwargs):
        if sys.platform == "win32":
            script = script.replace("python3 -I", shlex.quote(Path(sys.executable).as_posix()) + " -I")
        result = await asyncio.to_thread(
            subprocess.run, [shell, "-s"], cwd=tmp_path, input=script, text=True,
            capture_output=True, check=True,
        )
        return SimpleNamespace(exit_code=0, stdout=result.stdout)

    snapshot = await read_snapshot(
        SimpleNamespace(run=execute), ".", run("rev-parse", "HEAD"), None, ("test-credential",),
    )
    assert snapshot.paths == ("app.py",)
    assert "committed" in snapshot.excerpts["app.py"]
    assert "test-credential" not in snapshot.excerpts["app.py"]
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "local draft"
