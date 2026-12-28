from __future__ import annotations

import base64
import json
import re
import shlex
import uuid
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from ai_coding_harness.api.routes import resources as route
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.core.skill_spec import SkillFile, SkillPackage
from ai_coding_harness.db.dao import skill_drafts as drafts
from ai_coding_harness.db.models import AgentSession, Plan, User
from ai_coding_harness.server.resources import PREVIEW_BYTES, ResourceError, relative_path
from ai_coding_harness.tools.artifacts import build_artifact_tool
from tests.postgres_database import PostgresTestDatabase, postgres_url
from tests.session_factory import single_repo_session


class Sandbox:
    available = True

    def __init__(self, files):
        self.files = files
        self.calls = []
        self.revision = 1

    async def run(self, command, **_):
        assert self.available, "published files must not require a working sandbox"
        prefix, root, name, offset, limit, line = shlex.split(command)[3:]
        assert "os.O_NOFOLLOW" in prefix
        self.calls.append((root, name, int(limit)))
        content = self.files.get(name)
        if content is None:
            return SimpleNamespace(ok=False)
        start, count, first = int(offset), int(limit), int(line)
        if first > 1:
            start = sum(len(ln) for ln in content.splitlines(keepends=True)[:first - 1])
        response = [start, len(content), first, [1, 2, len(content), self.revision],
                    base64.b64encode(content[start:start + count]).decode()]
        return SimpleNamespace(ok=True, stdout=json.dumps(response))


@pytest.fixture
async def resources(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, database_url=postgres_url(),
    )
    settings = settings.model_copy(update={
        "archive_minio_access_key": "test-key", "archive_minio_secret_key": "test-secret",
    })
    objects = {}

    class MinioResponse(BytesIO):
        def stream(self, chunk_size):
            while chunk := self.read(chunk_size):
                yield chunk

        def release_conn(self):
            pass

    class FakeMinio:
        def __init__(self, *args, **kwargs):
            pass

        def fput_object(self, bucket, key, source, *, content_type):
            from pathlib import Path
            objects[bucket, key] = Path(source).read_bytes()

        def get_object(self, bucket, key, *, offset=0, length=None):
            return MinioResponse(objects[bucket, key][offset:None if length is None else offset + length])

        def stat_object(self, bucket, key):
            from minio.error import S3Error
            if (bucket, key) not in objects:
                raise S3Error(None, "NoSuchKey", "Missing test object", key, "test", "test")
            return SimpleNamespace(size=len(objects[bucket, key]))

        def remove_object(self, bucket, key):
            objects.pop((bucket, key), None)

    monkeypatch.setattr("minio.Minio", FakeMinio)
    database = PostgresTestDatabase(settings)
    await database.prepare()
    session_ids = [uuid.uuid4(), uuid.uuid4()]
    async with database.session() as sql:
        sql.add_all([User(id=1, username="owner"), User(id=2, username="other")])
        await sql.flush()
        sessions = [AgentSession(public_id=public_id, user_id=1) for public_id in session_ids]
        sql.add_all(sessions)
        await sql.flush()
        sql.add_all([
            Plan(session_id=sessions[0].id, title=title,
                 content=title, status=status)
            for title, status in [("原方案", "superseded"), ("新方案", "pending")]
        ])
    sandbox = Sandbox({"src/a.py": b"x" * PREVIEW_BYTES + "你好\n".encode(),
                       "deliverable.md": b"# Report\n" * 25000})
    app = FastAPI()
    app.include_router(route.router)
    app.state.settings = settings
    app.state.database = database
    sandbox.database = database
    sandbox.session_db_id = sessions[0].id
    repo = RepoSpec(platform=Platform.GITHUB, owner="acme", repo="demo", token="")
    lookups = {
        str(row.public_id): single_repo_session(str(row.public_id), row.id, repo, user_id=1)
        for row in sessions
    }

    async def ensure_runtime(_):
        assert sandbox.available
        return SimpleNamespace(sandbox=sandbox)

    async def resolve(request, session_id):
        assert request.state.auth_user.id == 1
        return lookups[session_id]

    monkeypatch.setattr(route, "resolve_session", resolve)
    app.state.manager = SimpleNamespace(settings_for=lambda _: settings, ensure_runtime=ensure_runtime)

    @app.middleware("http")
    async def principal(request, call_next):
        request.state.auth_user = SimpleNamespace(id=int(request.headers.get("x-test-user", "1")), role="user")
        return await call_next(request)

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, session_ids, sandbox, settings
    finally:
        await database.dispose()


async def test_historical_plan_is_selected_by_id_with_session_scope(resources):
    client, sessions, sandbox, _ = resources
    first = await client.get(f"/sessions/{sessions[0]}/resources/plan/1")
    assert first.status_code == 200
    assert first.json()["content"] == "原方案"
    async with sandbox.database.session() as db:
        plan = await db.get(Plan, 1)
        plan.status = "closed"
    removed = await client.get(f"/sessions/{sessions[0]}/resources/plan/1")
    assert removed.status_code == 200 and not removed.json()["content"]
    assert "删除" in removed.json()["message"]
    assert (await client.get(f"/sessions/{sessions[1]}/resources/plan/1")).status_code == 404
    assert sandbox.calls == []


async def test_workspace_preview_is_bounded_and_tracks_changes(resources):
    client, sessions, sandbox, _ = resources
    url = f"/sessions/{sessions[0]}/resources/workspace/src/a.py"
    first = (await client.get(url, params={"session_repo_id": 1})).json()
    assert len(first["content"]) == PREVIEW_BYTES
    second = (await client.get(url, params={
        "session_repo_id": 1, "offset": first["next_offset"], "version": first["version"],
    })).json()
    assert second["content"] == "你好\n" and second["next_offset"] is None
    assert sandbox.calls[0][1:] == ("src/a.py", PREVIEW_BYTES)
    sandbox.revision += 1
    stale = await client.get(url, params={
        "session_repo_id": 1, "offset": first["next_offset"], "version": first["version"],
    })
    assert stale.status_code == 409


@pytest.mark.parametrize("area", ["drafts", "imports"])
async def test_skill_creator_preview_is_scoped_to_the_session(resources, area):
    client, sessions, sandbox, _ = resources
    name = f"{area}/{sessions[0]}/agent-search/SKILL.md"
    sandbox.files[name] = b"# AgentSearch"
    endpoint = f"/resources/sandbox/skill-creator/{name}"
    preview = await client.get(f"/sessions/{sessions[0]}{endpoint}")
    assert preview.status_code == 200
    assert preview.json()["format"] == "markdown"
    assert preview.json()["content"] == "# AgentSearch"
    assert (await client.get(f"/sessions/{sessions[1]}{endpoint}")).status_code == 404
    assert sandbox.calls == [("/ai_coding/skill-creator", name, PREVIEW_BYTES)]


async def test_saved_skill_draft_preview_does_not_need_a_sandbox(resources):
    client, sessions, sandbox, _ = resources
    package = SkillPackage(
        document="---\nname: example\ndescription: A sample\n---\n# Saved",
        files={"assets/note.txt": SkillFile(content=b"from database")},
    )
    await drafts.persist(sandbox.database, sandbox.session_db_id, 1, "example", package,
                         expected_revision=None, base_version=None)
    sandbox.available = False
    url = f"/sessions/{sessions[0]}/resources/sandbox/skill-creator/drafts/{sessions[0]}/example"
    preview = await client.get(f"{url}/assets/note.txt")
    assert preview.status_code == 200
    assert preview.json()["content"] == "from database"
    assert not sandbox.calls


async def test_published_artifact_is_private_and_downloads_after_sandbox_disappears(resources):
    client, sessions, sandbox, settings = resources
    tool = build_artifact_tool(settings, sandbox, str(sessions[0]))
    result = await tool.ainvoke({"path": "/tmp/deliverable.md"})
    match = re.search(r"\]\((/sessions/[^)]+)\)", result)
    assert match, result
    url = match[1]
    assert len(sandbox.calls) > 1
    sandbox.available = False
    preview = await client.get(url)
    assert preview.status_code == 200 and preview.json()["format"] == "markdown"
    page = preview.json()
    assert 0 < page["next_offset"] == len(page["content"].encode()) <= PREVIEW_BYTES
    assert (await client.get(url, headers={"x-test-user": "2"})).status_code == 404
    assert (await client.get(url.replace(str(sessions[0]), str(sessions[1])))).status_code == 404
    download = await client.get(preview.json()["download_url"])
    assert download.content == sandbox.files["deliverable.md"]
    partial = await client.get(preview.json()["download_url"], headers={"Range": "bytes=0-7"})
    assert partial.status_code == 206 and partial.content == b"# Report"


@pytest.mark.parametrize("path", ["../file", "a/.git/config", "a/.ENV", "a//b", "d:/secret", "a\\b"])
def test_invalid_workspace_paths_are_rejected(path):
    with pytest.raises(ResourceError):
        relative_path(path)
