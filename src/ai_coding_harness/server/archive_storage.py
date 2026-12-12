"""Multi Worker object-store interfaces and construction."""

from __future__ import annotations

import hashlib
import io
import os
from datetime import timedelta
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Protocol

from ai_coding_harness.config import Settings


class ObjectStore(Protocol):
    def save(self, key: str, source: Path, sha256: str, *, content_type: str = "application/zip") -> None: ...
    def open(self, key: str, size: int) -> BinaryIO: ...
    def size(self, key: str) -> int: ...
    def remove(self, key: str) -> None: ...
    def local_path(self, key: str) -> Path | None: ...
    def download_url(self, key: str) -> str | None: ...


def archive_digest(file) -> str:
    return hashlib.file_digest(file, "sha256").hexdigest()


def discard_uncommitted_archive(store: ObjectStore, key: str) -> None:
    try:
        store.remove(key)
    except Exception:
        import logging

        logging.getLogger(__name__).exception("清理未提交归档失败：key=%s", key)


def build_object_store(settings: Settings, *, local_directory: str) -> ObjectStore:
    return MinioArchiveStore(settings)


def archive_store(settings: Settings) -> ObjectStore:
    return MinioArchiveStore(settings)


class _ObjectReader(io.RawIOBase):
    """Provide ZipFile seek/read operations using object-store range requests."""

    def __init__(self, size: int, fetch: Callable[[int, int], bytes]) -> None:
        super().__init__()
        self._size = size
        self._fetch = fetch
        self._offset = 0

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._offset

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_CUR:
            offset += self._offset
        elif whence == os.SEEK_END:
            offset += self._size
        elif whence != os.SEEK_SET:
            raise ValueError("Unsupported seek origin")
        if offset < 0:
            raise OSError("Negative archive offset")
        self._offset = offset
        return offset

    def read(self, size: int = -1) -> bytes:
        remaining = max(0, self._size - self._offset)
        length = remaining if size < 0 else min(size, remaining)
        if length == 0:
            return b""
        data = self._fetch(self._offset, length)
        if len(data) != length:
            raise OSError("Incomplete archive range")
        self._offset += length
        return data


class MinioArchiveStore:
    def __init__(self, settings: Settings) -> None:
        from minio import Minio

        if not (settings.archive_minio_access_key and settings.archive_minio_secret_key):
            raise ValueError("会话归档的 MinIO 凭据未配置")
        self._bucket = settings.archive_minio_bucket
        self._client = Minio(
            settings.archive_minio_endpoint,
            access_key=settings.archive_minio_access_key,
            secret_key=settings.archive_minio_secret_key,
            secure=settings.archive_minio_secure,
        )

    def save(
        self, key: str, source: Path, sha256: str, *, content_type: str = "application/zip",
    ) -> None:
        self._client.fput_object(self._bucket, key, str(source), content_type=content_type)
        response = self._client.get_object(self._bucket, key)
        try:
            digest = hashlib.sha256()
            for chunk in response.stream(1024 * 1024):
                digest.update(chunk)
            if digest.hexdigest() != sha256:
                raise OSError("Archive digest verification failed")
        finally:
            response.close()
            response.release_conn()

    def open(self, key: str, size: int) -> _ObjectReader:
        def fetch(offset: int, length: int) -> bytes:
            response = self._client.get_object(self._bucket, key, offset=offset, length=length)
            try:
                return response.read()
            finally:
                response.close()
                response.release_conn()

        return _ObjectReader(size, fetch)

    def local_path(self, key: str) -> None:
        return None

    def size(self, key: str) -> int:
        from minio.error import S3Error

        try:
            return self._client.stat_object(self._bucket, key).size
        except S3Error as exc:
            if exc.code in {"NoSuchKey", "NoSuchObject"}:
                raise FileNotFoundError(key) from exc
            raise

    def download_url(self, key: str) -> str:
        return self._client.presigned_get_object(
            self._bucket,
            key,
            expires=timedelta(minutes=5),
            response_headers={
                "response-content-disposition": f'attachment; filename="{Path(key).name}"',
            },
        )

    def remove(self, key: str) -> None:
        self._client.remove_object(self._bucket, key)
