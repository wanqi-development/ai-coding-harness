"""Encrypted Redis KV for submitted command input and temporary task variables."""

import json
import logging
from base64 import urlsafe_b64decode, urlsafe_b64encode
from os import urandom
from typing import Any

from ai_coding_harness.config import Settings
from ai_coding_harness.db.dao.command_environment import environment_cipher

logger = logging.getLogger(__name__)


class TemporaryCredentials:
    def __init__(self, redis: Any, settings: Settings) -> None:
        self._redis = redis
        self._settings = settings

    def submission_key(self, reference: str) -> str:
        return f"{self._settings.redis_prefix}command-credentials:input:{reference}"

    def task_key(self, user_id: int, session_id: int, repo_id: int, task_id: int) -> str:
        return f"{self._settings.redis_prefix}command-credentials:task:{user_id}:{session_id}:{repo_id}:{task_id}"

    def _seal(self, key: str, payload: dict) -> str:
        nonce = urandom(12)
        ciphertext = environment_cipher(self._settings).encrypt(nonce, json.dumps(payload).encode(), key.encode())
        return urlsafe_b64encode(nonce + ciphertext).decode()

    async def read(self, key: str) -> dict | None:
        raw = await self._redis.get(key)
        if raw is None:
            return None
        sealed = urlsafe_b64decode(raw)
        return json.loads(environment_cipher(self._settings).decrypt(sealed[:12], sealed[12:], key.encode()))

    async def submit(self, reference: str, *, mode: str, values: dict[str, str]) -> None:
        key = self.submission_key(reference)
        await self._redis.set(key, self._seal(key, {"mode": mode, "values": values}),
                              ex=self._settings.command_credential_ttl_seconds, nx=True)

    async def update_task(self, key: str, values: dict[str, str]) -> None:
        merged = {**(await self.read(key) or {}), **values}
        await self._redis.set(key, self._seal(key, merged), ex=self._settings.task_credential_ttl_seconds)

    async def discard(self, key: str) -> None:
        try:
            await self._redis.delete(key)
        except Exception:
            logger.warning("清理临时命令凭证失败，等待 Redis TTL 回收")
