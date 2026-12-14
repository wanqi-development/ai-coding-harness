"""Encrypted Redis KV for submitted command input and temporary task variables."""

import json
import logging
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Callable
from os import urandom
from typing import Any

from redis.exceptions import WatchError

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

    def _unseal(self, key: str, raw: str | bytes | None) -> dict | None:
        if raw is None:
            return None
        sealed = urlsafe_b64decode(raw)
        return json.loads(environment_cipher(self._settings).decrypt(sealed[:12], sealed[12:], key.encode()))

    async def read(self, key: str) -> dict | None:
        return self._unseal(key, await self._redis.get(key))

    async def submit(self, reference: str, *, mode: str, values: dict[str, str]) -> None:
        key = self.submission_key(reference)
        await self._redis.set(key, self._seal(key, {"mode": mode, "values": values}),
                              ex=self._settings.command_credential_ttl_seconds, nx=True)

    async def update_task(self, key: str, values: dict[str, str]) -> None:
        await self._change_task(key, lambda current: {**current, **values}, preserve_ttl=False)

    async def invalidate_task_variable(self, key: str, name: str) -> bool:
        def remove(current: dict[str, str]) -> dict[str, str] | None:
            if name not in current:
                return None
            del current[name]
            return current

        return await self._change_task(key, remove, preserve_ttl=True)

    async def _change_task(
        self, key: str, change: Callable[[dict[str, str]], dict[str, str] | None], *, preserve_ttl: bool,
    ) -> bool:
        while True:
            try:
                async with self._redis.pipeline() as pipe:
                    await pipe.watch(key)
                    current = self._unseal(key, await pipe.get(key)) or {}
                    updated = change(current)
                    if updated is None:
                        return False
                    pipe.multi()
                    if not updated:
                        pipe.delete(key)
                    elif preserve_ttl:
                        pipe.set(key, self._seal(key, updated), keepttl=True, xx=True)
                    else:
                        pipe.set(key, self._seal(key, updated), ex=self._settings.task_credential_ttl_seconds)
                    results = await pipe.execute()
                    return bool(results[0])
            except WatchError:
                continue

    async def discard(self, key: str) -> None:
        try:
            await self._redis.delete(key)
        except Exception:
            logger.warning("清理临时命令凭证失败，等待 Redis TTL 回收")
