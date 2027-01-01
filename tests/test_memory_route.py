"""Read the actual published catalog through HTTP with a real session and isolated PostgreSQL."""

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ai_coding_harness.api.routes import resources
from ai_coding_harness.api.routes import sessions as sessions_route
from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE, memory_path
from ai_coding_harness.db.dao.session_repositories import add_binding
from ai_coding_harness.db.models import SessionRepository
from tests.test_memory_initialization import COMMIT, env  # noqa: F401

PLATFORM, OWNER, REPO = "gitee", "OWNER", "REPO"


@pytest.fixture
async def panel(env):  # noqa: F811
    app = FastAPI()
    app.include_router(sessions_route.router)
    app.include_router(resources.router)
    app.state.database = env.db
    app.state.manager = SimpleNamespace(repository_memory=env.service, settings_for=env.service.settings_for)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        env.url = f"/sessions/{env.session.public_id}/memory"
        yield client


async def test_panel_never_generates_or_returns_unpublished_files(panel, env):  # noqa: F811
    await env.store.aput(MEMORIES_NAMESPACE, env.key, {"content": "legacy"})
    for url in [env.url, env.url, env.url + "/document?path=features/login.md"]:
        result = await panel.get(url)
        assert result.status_code == 200
        assert result.json()["status"] == "empty" and result.json()["content"] is None
        assert "legacy" not in result.text
    env.model.ainvoke.assert_not_called()
    env.service.workspaces.resolve_repository_base.assert_not_called()


async def test_panel_reads_only_the_current_catalog(panel, env):  # noqa: F811
    assert await env.service.ensure_initialized(env.session, env.runtime, "qa") == "ready"
    result = await panel.get(env.url)
    assert result.status_code == 200
    index = result.json()
    assert index["path"] == memory_path(PLATFORM, OWNER, REPO)
    assert index["content"] == (await env.store.aget(MEMORIES_NAMESPACE, env.key)).value["content"]
    assert index["status"] == "ready" and index["base_ref"] == "main" and index["refreshed_at"]
    assert any(item["path"] == "features/login.md" for item in index["documents"])
    path = env.url + "/document"
    doc = (await panel.get(path, params={"path": "./features//login.md"})).json()
    assert doc["commit_sha"] == index["commit_sha"] == COMMIT
    assert doc["path"] == "features/login.md" and "示例" in doc["content"]
    await env.store.aput(MEMORIES_NAMESPACE, env.key.replace("index.md", "secret.md"), {"content": "private"})
    for name in ["secret.md", "../features/login.md", "/memories/github/a/b/features/login.md", "index.md"]:
        assert (await panel.get(path, params={"path": name})).status_code == 404
    env.settings.gitee_base_branch = "dev"
    for url in [env.url, path + "?path=features/login.md"]:
        body = (await panel.get(url)).json()
        assert body["status"] == "conflict" and not body["content"] and not body["commit_sha"]
    env.model.ainvoke.assert_awaited_once()


async def test_panel_rejects_missing_sessions_and_bindings(panel, env):  # noqa: F811
    assert (await panel.get("/sessions/not-a-uuid/memory")).status_code == 400
    assert (await panel.get(f"/sessions/{uuid4()}/memory")).status_code == 404
    assert (await panel.get(env.url + "?session_repo_id=999")).status_code == 404
    async with env.db.session() as db:
        await db.delete(await db.get(SessionRepository, env.db.binding_id))
    assert (await panel.get(env.url)).status_code == 409


async def test_panel_uses_explicit_session_binding_for_multiple_repositories(panel, env):  # noqa: F811
    async with env.db.session() as db:
        await add_binding(db, session_id=env.session.db_id, platform="gitee", owner="other", name="repo",
                          url="https://gitee.com/other/repo")
    assert (await panel.get(env.url)).status_code == 422
    assert (await panel.get(env.url, params={"session_repo_id": env.db.binding_id})).json()["status"] == "empty"


async def test_resource_previews_do_not_render_null_or_hide_status(panel, env):  # noqa: F811
    root = f"/sessions/{env.session.public_id}/resources/memory/"
    for name in ("index.md", "features/login.md"):
        result = await panel.get(root + name)
        assert result.status_code == 200 and "尚未初始化" in result.json()["content"]
    env.model.ainvoke.assert_not_called()
    assert await env.service.ensure_initialized(env.session, env.runtime, "qa") == "ready"
    assert "示例" in (await panel.get(root + "features/login.md")).json()["content"]
    env.settings.gitee_base_branch = "dev"
    result = await panel.get(root + "features/login.md")
    assert "基准不一致" in result.text and "示例" not in result.text
