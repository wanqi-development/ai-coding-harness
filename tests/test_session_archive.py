"""Archive rotation, workspace handoff, pagination, and rollback."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import minio
import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from sqlalchemy import func, select

from ai_coding_harness.api.routes import sessions
from ai_coding_harness.api.routes.chat import router as chat_router
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import (
    AgentSession,
    SessionArchive,
    SessionRecord,
    SessionRecordDetail,
    User,
)
from ai_coding_harness.server.archive_storage import LocalArchiveStore, MinioArchiveStore
from ai_coding_harness.server.session_archive import read_archive_page
from ai_coding_harness.session.manager import SessionManager


@pytest.fixture
async def archive_app(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        deployment_mode="standalone",
        sqlite_path=str(tmp_path / "harness.sqlite3"),
        wsl_root=str(tmp_path / "wsl"),
        wsl_projects_root=str(tmp_path / "projects"),
    )
    database = Database(settings)
    await database.prepare()
    manager = SessionManager(
        settings=settings,
        model_for=lambda *_: None,
        fallback_for=lambda *_: None,
        web_search_tool=None,
        store=InMemoryStore(),
        checkpointer=InMemorySaver(),
        database=database,
    )
    public_id = uuid.uuid4()
    workspace = manager._provider._client(str(public_id))
    workspace.root.mkdir(parents=True)
    workspace.project_root.mkdir(parents=True)
    unfinished = workspace.project_root / "unfinished.txt"
    unfinished.write_text("uncommitted work", encoding="utf-8")
    monkeypatch.setattr(manager._provider, "initialize", AsyncMock())
    async with database.session() as db:
        db.add_all([User(id=1, username="owner"), User(id=2, username="another")])
        await db.flush()
        source = AgentSession(
            public_id=public_id,
            user_id=1,
            git_platform="github",
            title="原会话",
            sandbox_id=workspace.id,
            workspace_volume=f"wsl-{public_id}",
            workspace_status="ready",
        )
        db.add(source)
        await db.flush()
        await dao.create_repository(
            db,
            session_id=source.id,
            owner="owner",
            name="repo",
            url="https://github.com/owner/repo",
            platform="github",
        )
        task = await dao.create_work_task(
            db,
            scope=dao.WorkTaskScope(1, "github", "owner", "repo"),
            title="进行中的代码任务",
            requirement_summary="继续修改",
            branch="feature/keep",
        )
        records = [
            SessionRecord(
                session_id=source.id,
                type="user" if index % 2 == 0 else "assistant",
                ref_id=index if index == 1 else None,
            )
            for index in range(103)
        ]
        db.add_all(records)
        await db.flush()
        db.add_all(
            SessionRecordDetail(
                record_id=record.id,
                content=f"消息 {index}",
                extra={"parts": [{"kind": "text", "content": f"消息 {index}"}]},
            )
            for index, record in enumerate(records)
        )

    app = FastAPI()
    app.include_router(sessions.router)
    app.include_router(chat_router)
    app.state.settings = settings
    app.state.database = database
    app.state.manager = manager
    app.state.runs = SimpleNamespace(
        is_running=AsyncMock(return_value=False),
        is_busy_for_archive=AsyncMock(return_value=False),
        start=AsyncMock(),
    )

    @app.middleware("http")
    async def bind_user(request: Request, call_next):
        request.state.auth_user = SimpleNamespace(
            id=int(request.headers.get("x-user", "1")),
            role=request.headers.get("x-role", "member"),
        )
        return await call_next(request)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            yield app, client, source, task.id, unfinished
    finally:
        await manager.close_local_runtimes()
        await database.dispose()


async def test_archive_rotates_chat_without_moving_workspace(archive_app):
    app, client, source, task_id, unfinished = archive_app
    base = f"/sessions/{source.public_id}"

    denied = await client.post(f"{base}/archive-and-continue", headers={"x-user": "2"})
    assert denied.status_code == 404
    response = await client.post(f"{base}/archive-and-continue")
    assert response.status_code == 200, response.text
    successor = response.json()["session_id"]
    assert successor != str(source.public_id)
    retry = await client.post(f"{base}/archive-and-continue")
    assert retry.json() == {"session_id": successor, "workspace_status": "ready", "reused": True}

    assert (await client.get(base)).json()["status"] == "archived"
    assert (await client.get("/sessions")).json()[1]["status"] == "archived"
    assert (await client.post(f"{base}/workspace")).status_code == 409
    assert (await client.patch(f"{base}/title", json={"title": "archived-name"})).status_code == 409
    assert (await client.delete(base)).status_code == 409
    assert (await client.post(f"/chat/{source.public_id}", json={"message": "hi"})).status_code == 409
    assert (await client.get(f"{base}/archive", headers={"x-user": "2"})).status_code == 404
    assert (await client.get(f"{base}/archive/records", headers={"x-user": "2"})).status_code == 404
    assert (await client.get(f"{base}/archive/download", headers={"x-user": "2"})).status_code == 404
    assert (await client.get(f"{base}/archive")).json()["record_count"] == 103
    assert (await client.get(f"/sessions/{successor}/records")).json()["items"] == []
    latest = (await client.get(f"{base}/archive/records", params={"limit": 7})).json()
    assert [item["content"] for item in latest["items"]] == [f"消息 {i}" for i in range(96, 103)]
    assert all(item["created_at"].endswith("Z") for item in latest["items"])
    earlier = (
        await client.get(
            f"{base}/archive/records",
            params={"limit": 100, "before_id": latest["next_before_id"]},
        )
    ).json()
    assert [item["content"] for item in earlier["items"]] == [f"消息 {i}" for i in range(96)]
    assert not earlier["has_more"]
    archive = await client.get(f"{base}/archive/download")
    assert archive.status_code == 200
    with ZipFile(io.BytesIO(archive.content)) as downloaded:
        assert json.loads(downloaded.read("manifest.json"))["record_count"] == 103
        assert len(json.loads(downloaded.read("index.json"))) == 2
        lines = downloaded.read("records/chunk-0001.ndjson").splitlines()
        assert json.loads(lines[1])["ref_id"] == 1

    ready = await client.post(f"/sessions/{successor}/workspace")
    assert ready.status_code == 200, ready.text
    runtime = app.state.manager._runtimes[successor]
    assert runtime.sandbox.id == source.sandbox_id
    assert unfinished.read_text(encoding="utf-8") == "uncommitted work"
    async with app.state.database.session() as db:
        assert await db.scalar(select(func.count()).select_from(SessionRecord)) == 0
        assert await db.scalar(select(func.count()).select_from(SessionRecordDetail)) == 0
        assert await db.scalar(select(func.count()).select_from(SessionArchive)) == 1
        work = await dao.active_work_task(db, scope=dao.WorkTaskScope(1, "github", "owner", "repo"))
        assert work is not None and work[0].id == task_id and work[0].branch == "feature/keep"


async def test_admin_can_read_other_users_history_stream_and_archive(archive_app):
    app, client, source, _, _ = archive_app
    base = f"/sessions/{source.public_id}"
    stream = f"/chat/{source.public_id}/stream"
    outsider = {"x-user": "2"}
    admin = {**outsider, "x-role": "admin"}
    run_id = "b" * 32

    async def output(session_id, after, *, run_id):
        assert session_id == str(source.public_id) and run_id == "b" * 32
        yield after + 1, {"type": "done"}

    app.state.runs.subscribe = output
    app.state.runs.has_run = AsyncMock(side_effect=lambda _, candidate: candidate == run_id)

    assert (await client.get("/sessions", headers=outsider)).json() == []
    assert (await client.get("/sessions?all_users=true", headers=outsider)).status_code == 403
    all_sessions = await client.get("/sessions?all_users=true", headers=admin)
    assert all_sessions.json()[0]["user_id"] == 1
    assert all_sessions.json()[0]["read_only"]
    assert (await client.get(base, headers=admin)).json()["read_only"]
    assert (await client.get(f"{base}/records", headers=admin)).status_code == 200
    assert (await client.get(stream, params={"run_id": run_id}, headers=outsider)).status_code == 404
    response = await client.get(stream, params={"run_id": run_id, "after": 2}, headers=admin)
    assert response.status_code == 200 and response.headers["X-Run-ID"] == run_id
    assert "id: 3" in response.text
    expired = await client.get(stream, params={"run_id": "a" * 32}, headers=admin)
    assert expired.status_code == 410
    assert (await client.post(f"{base}/workspace", headers=admin)).status_code == 404
    assert (await client.post(f"{base}/cancel", headers=admin)).status_code == 404
    assert (await client.delete(base, headers=admin)).status_code == 404
    assert (await client.post(f"{base}/archive-and-continue", headers=admin)).status_code == 404
    blocked = await client.post(f"/chat/{source.public_id}", headers=admin, json={"message": "hi"})
    assert blocked.status_code == 404
    assert (await client.post(f"{base}/archive-and-continue")).status_code == 200
    assert (await client.get(f"{base}/archive/records", headers=admin)).status_code == 200
    assert (await client.get(f"{base}/archive/download", headers=admin)).status_code == 200


async def test_archive_excludes_running_turn_and_concurrent_chat(archive_app, monkeypatch):
    app, client, source, _, _ = archive_app
    base = f"/sessions/{source.public_id}"
    app.state.runs.is_busy_for_archive.return_value = True
    assert (await client.post(f"{base}/archive-and-continue")).status_code == 409
    app.state.runs.is_busy_for_archive.return_value = False
    captured = asyncio.Event()
    release = asyncio.Event()
    store_archive = sessions.store_archive

    async def paused_save(*args):
        captured.set()
        await release.wait()
        return await store_archive(*args)

    monkeypatch.setattr(sessions, "store_archive", paused_save)
    pending = asyncio.create_task(client.post(f"{base}/archive-and-continue"))
    await asyncio.wait_for(captured.wait(), timeout=5)
    try:
        chat = await client.post(f"/chat/{str(source.public_id).upper()}", json={"message": "race"})
        assert chat.status_code == 409
        assert (await client.post(f"{base}/archive-and-continue")).status_code == 409
        app.state.runs.start.assert_not_awaited()
    finally:
        release.set()
    assert (await pending).status_code == 200


async def test_archive_failure_preserves_active_chat(archive_app, monkeypatch):
    app, client, source, _, _ = archive_app
    base = f"/sessions/{source.public_id}"

    def fail_storage(*_args):
        raise OSError("test storage failure")

    with monkeypatch.context() as patch:
        patch.setattr(LocalArchiveStore, "save", fail_storage)
        assert (await client.post(f"{base}/archive-and-continue")).status_code == 503

    switch = sessions.switch_session

    async def fail_transaction(*args, **kwargs):
        await switch(*args, **kwargs)
        raise RuntimeError("test transaction failure")

    with monkeypatch.context() as patch:
        patch.setattr(sessions, "switch_session", fail_transaction)
        assert (await client.post(f"{base}/archive-and-continue")).status_code == 500

    assert (await client.get(base)).json()["status"] == "active"
    assert (await client.get(f"{base}/records")).json()["items"][-1]["content"] == "消息 102"
    assert not list(app.state.settings.standalone_database_path.parent.glob("archives/**/*.zip"))
    async with app.state.database.session() as db:
        assert await db.scalar(select(func.count()).select_from(SessionArchive)) == 0
        assert await db.scalar(select(func.count()).select_from(AgentSession)) == 1


def test_minio_verifies_object_and_reads_only_requested_zip_entries(tmp_path, monkeypatch):
    payload = b""
    ranges = []

    class Response(io.BytesIO):
        def stream(self, amount):
            while chunk := self.read(amount):
                yield chunk

        def release_conn(self):
            pass

    class Client:
        def fput_object(self, bucket, key, filename, **kwargs):
            nonlocal payload
            assert bucket == "session-archives" and key == "archive.zip"
            with open(filename, "rb") as file:
                payload = file.read()

        def get_object(self, _bucket, _key, *, offset=0, length=0):
            ranges.append((offset, length))
            return Response(payload[offset : offset + length] if length else payload)

        def presigned_get_object(self, _bucket, _key, **kwargs):
            assert kwargs["expires"].total_seconds() == 300
            return "http://minio.test/temporary-download"

    monkeypatch.setattr(minio, "Minio", lambda *_args, **_kwargs: Client())
    store = MinioArchiveStore(
        Settings(_env_file=None, archive_minio_access_key="test", archive_minio_secret_key="test")
    )
    file_path = tmp_path / "archive.zip"
    with ZipFile(file_path, "w") as archive:
        archive.writestr("old.ndjson", json.dumps({"id": 1, "content": " " * 100_000}))
        archive.writestr("previous.ndjson", b'{"id": 2, "content": "previous"}\n')
        archive.writestr("latest.ndjson", b'{"id": 3, "content": "new"}\n')
        archive.writestr(
            "index.json",
            json.dumps(
                [
                    {"name": "old.ndjson", "first_id": 1, "last_id": 1},
                    {"name": "previous.ndjson", "first_id": 2, "last_id": 2},
                    {"name": "latest.ndjson", "first_id": 3, "last_id": 3},
                ]
            ),
        )
    digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
    store.save("archive.zip", file_path, digest)
    ranges.clear()
    entry = SimpleNamespace(object_key="archive.zip", size_bytes=len(payload))
    assert read_archive_page(store, entry, before_id=None, limit=1) == (
        [{"id": 3, "content": "new"}],
        True,
        3,
    )
    assert sum(length for _, length in ranges) < len(payload)
    assert all(length > 0 for _, length in ranges)
    assert store.download_url("archive.zip").endswith("/temporary-download")
    with pytest.raises(OSError, match="digest"):
        store.save("archive.zip", file_path, "wrong digest")
