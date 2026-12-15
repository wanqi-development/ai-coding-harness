"""Multi Worker archive storage and range reads."""

import hashlib
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zipfile import ZipFile

import minio
import pytest

from ai_coding_harness.config import Settings
from ai_coding_harness.server import session_archive
from ai_coding_harness.server.archive_storage import MinioArchiveStore
from ai_coding_harness.server.session_archive import read_archive_page


@pytest.mark.asyncio
async def test_archive_successor_reuses_workspace_id(monkeypatch):
    workspace_id = uuid.uuid4()
    source = SimpleNamespace(
        id=10,
        public_id=uuid.uuid4(),
        user_id=3,
        git_platform="gitee",
        gitee_token=None,
        gitee_username=None,
        credential_version=0,
        workspace_id=workspace_id,
        sandbox_id="sandbox-1",
        workspace_volume="volume-1",
        workspace_status="ready",
        session_version=0,
        status="active",
    )
    repo = SimpleNamespace(
        owner="team", name="repo", platform="gitee", url="https://gitee.com/team/repo"
    )
    result = MagicMock()
    result.one.return_value = (source, repo)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[result, None])
    db.scalar = AsyncMock(return_value=0)
    db.flush = AsyncMock()
    monkeypatch.setattr(session_archive.dao, "lock_repo", AsyncMock())
    monkeypatch.setattr(session_archive.dao, "create_repository", AsyncMock())

    successor = await session_archive.switch_session(
        db,
        session_id=source.id,
        key="archive",
        sha256="digest",
        size=12,
        count=0,
    )

    assert successor.workspace_id == workspace_id
    assert successor.public_id != source.public_id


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
