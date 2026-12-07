"""Bounded workspace reads and durable, session-scoped artifact storage."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import mimetypes
import shlex
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from minio.error import S3Error

from ai_coding_harness.config import Settings
from ai_coding_harness.constants.paths import SKILL_CREATOR_DIR
from ai_coding_harness.server.archive_storage import (
    LocalArchiveStore,
    MinioArchiveStore,
    discard_uncommitted_archive,
)

logger = logging.getLogger(__name__)
PREVIEW_BYTES = 48 * 1024
TRANSFER_BYTES = 192 * 1024
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}

_READ_CHUNK = """import base64, json, os, stat, sys
root, name, offset, limit, line = sys.argv[1:]
offset, limit, line = map(int, (offset, limit, line))
directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    parts = name.split("/")
    for component in parts[:-1]:
        child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
        os.close(directory)
        directory = child
    descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
finally:
    os.close(directory)
with os.fdopen(descriptor, "rb") as source:
    before = os.fstat(source.fileno())
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("expected regular file")
    first_line = 1
    if line > 1:
        for line_number in range(1, line):
            while segment := source.readline(65536):
                if segment.endswith(b"\\n"):
                    break
            if not segment:
                first_line = line_number
                break
        else:
            first_line = line
        offset = source.tell()
    else:
        source.seek(offset)
    data = source.read(limit)
    after = os.fstat(source.fileno())
    revision = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    if revision[2:] != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise OSError("file changed during read")
    print(json.dumps([offset, before.st_size, first_line, revision, base64.b64encode(data).decode()]))
"""


class ResourceError(ValueError):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def relative_path(path: str) -> str:
    """Validate POSIX resource names before passing them to the sandbox."""
    parts = path.split("/")
    if (
        not path or len(path) > 1024 or "\\" in path or ":" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or any(
            part.casefold() in {"", ".", "..", ".git", ".secrets", ".env"}
            or (part.casefold().startswith(".env.") and part.casefold() not in {".env.example", ".env.sample"})
            for part in parts
        )
    ):
        raise ResourceError("资源路径无效或不可预览。")
    return path


def workspace_path(
    settings: Settings, repo: str, kind: str, name: str, *, session_id: str = "",
) -> tuple[str, str]:
    if kind == "workspace":
        return f"{settings.sandbox_project_dir.rstrip('/')}/{repo}", relative_path(name)
    area, separator, path = name.partition("/")
    if separator and area == "skill-creator":
        path = relative_path(path)
        parts = path.split("/")
        if parts[0] in {"drafts", "imports", "dependencies"} and (
            not session_id or len(parts) < 3 or parts[1] != session_id
        ):
            raise ResourceError("本会话中没有该 Skill 文件。", 404)
        return SKILL_CREATOR_DIR, path
    if not separator or area not in {"output", "tmp", "system-tmp"}:
        raise ResourceError("沙箱资源须位于可预览目录。")
    roots = {"output": settings.sandbox_output_dir, "tmp": settings.sandbox_tmp_dir,
             "system-tmp": "/tmp"}
    return roots[area], relative_path(path)


@dataclass(frozen=True)
class FileChunk:
    offset: int
    size: int
    first_line: int
    revision: tuple[int, ...]
    data: bytes


async def read_sandbox_chunk(
    sandbox, root: str, path: str, *, offset: int = 0, limit: int = PREVIEW_BYTES, line: int = 1,
) -> FileChunk:
    path = relative_path(path)
    command = shlex.join([
        "python3", "-I", "-c", _READ_CHUNK, root, path, str(offset), str(limit), str(line),
    ])
    result = await sandbox.run(command, timeout=timedelta(seconds=25))
    if not result.ok:
        raise ResourceError("沙箱文件不存在、不可读取或已发生变化。", 404)
    try:
        # The command transport may split a long stdout record into log entries.
        serialized = result.stdout.replace("\r", "").replace("\n", "")
        start, size, first_line, revision, encoded = json.loads(serialized)
        data = base64.b64decode(encoded, validate=True)
        if len(data) != max(0, min(limit, size - start)):
            raise ValueError("incomplete chunk")
        return FileChunk(start, size, first_line, tuple(revision), data)
    except (TypeError, ValueError, binascii.Error) as exc:
        raise ResourceError("沙箱没有返回完整的文件片段。", 502) from exc


def mime_for(filename: str) -> str:
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def is_markdown(filename: str) -> bool:
    return PurePosixPath(filename).suffix.lower() in {".md", ".markdown"}


@dataclass(frozen=True)
class Artifact:
    filename: str
    size: int
    media_type: str
    sha256: str


def artifact_store(settings: Settings) -> LocalArchiveStore | MinioArchiveStore:
    return (
        LocalArchiveStore(settings.standalone_database_path.parent / "artifacts")
        if settings.is_standalone else MinioArchiveStore(settings)
    )


def artifact_key(session_id: str, artifact_id: str) -> str:
    try:
        return f"resources/{UUID(session_id)}/{UUID(artifact_id)}"
    except ValueError as exc:
        raise ResourceError("交付物不存在。", 404) from exc


def _save_object(store, key: str, path: Path, digest: str, media_type: str) -> None:
    if isinstance(store, MinioArchiveStore):
        store.save(key, path, digest, content_type=media_type)
    else:
        store.save(key, path, digest)


def _store_artifact(settings: Settings, key: str, data: Path, metadata: Path, item: Artifact) -> None:
    store = artifact_store(settings)
    try:
        _save_object(store, key + "/file", data, item.sha256, item.media_type)
        _save_object(
            store, key + "/metadata.json", metadata,
            hashlib.sha256(metadata.read_bytes()).hexdigest(), "application/json",
        )
    except Exception:
        discard_uncommitted_archive(store, key + "/metadata.json")
        discard_uncommitted_archive(store, key + "/file")
        raise


async def publish_artifact(settings: Settings, sandbox, session_id: str, path: str) -> tuple[str, Artifact]:
    root = settings.sandbox_output_dir.rstrip("/")
    if path.startswith("/"):
        roots = tuple(dict.fromkeys((root, settings.sandbox_tmp_dir.rstrip("/"), "/tmp")))
        root = next((allowed for allowed in roots if path.startswith(allowed + "/")), "")
        if not root:
            raise ResourceError("只能发布输出目录或临时目录中的文件。")
        path = path.removeprefix(root + "/")
    path = relative_path(path)
    filename = PurePosixPath(path).name
    media_type = mime_for(filename)
    first = await read_sandbox_chunk(sandbox, root, path, limit=TRANSFER_BYTES)
    artifact_id = str(uuid4())
    key = artifact_key(session_id, artifact_id)
    with TemporaryDirectory(prefix="harness-artifact-") as temporary:
        data_path, meta_path = Path(temporary) / "file", Path(temporary) / "metadata.json"
        digest = hashlib.sha256()
        chunk = first
        with data_path.open("wb") as output:
            while True:
                output.write(chunk.data)
                digest.update(chunk.data)
                offset = chunk.offset + len(chunk.data)
                if offset >= first.size:
                    break
                chunk = await read_sandbox_chunk(
                    sandbox, root, path, offset=offset, limit=TRANSFER_BYTES,
                )
                if chunk.revision != first.revision:
                    raise ResourceError("文件在发布过程中发生变化，请先保存完整文件再重试。", 409)
        item = Artifact(filename, first.size, media_type, digest.hexdigest())
        meta_path.write_text(json.dumps(asdict(item), ensure_ascii=False), encoding="utf-8")
        # Wait for the blocking upload before closing the temporary files on cancellation.
        operation = asyncio.create_task(
            asyncio.to_thread(_store_artifact, settings, key, data_path, meta_path, item)
        )
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError:
            try:
                await operation
            except Exception:
                logger.exception("取消期间上传交付物失败")
            else:
                store = artifact_store(settings)
                await asyncio.to_thread(discard_uncommitted_archive, store, key + "/metadata.json")
                await asyncio.to_thread(discard_uncommitted_archive, store, key + "/file")
            raise
    return artifact_id, item


def read_artifact(settings: Settings, key: str) -> tuple[LocalArchiveStore | MinioArchiveStore, Artifact]:
    store = artifact_store(settings)
    meta_key = key + "/metadata.json"
    try:
        size = store.size(meta_key)
        if size > 8 * 1024:
            raise ResourceError("交付物元数据不可读取。", 502)
        with store.open(meta_key, size) as source:
            item = Artifact(**json.load(source))
    except FileNotFoundError as exc:
        raise ResourceError("交付物不存在。", 404) from exc
    except S3Error as exc:
        if exc.code in {"NoSuchKey", "NoSuchObject"}:
            raise ResourceError("交付物不存在。", 404) from exc
        raise
    return store, item
