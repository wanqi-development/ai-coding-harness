"""Account-scoped preferences and their Markdown representation."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from langgraph.store.base import BaseStore, Item

from ai_coding_harness.safety.redact import detect_credential

_KEY = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_PAGE_SIZE = 100
_HEADINGS = {"workflow": "需求协作", "git": "Git 与分支", "response": "沟通与输出"}
PREFERENCE_CONTEXT_MAX_CHARS = 2000
LEGACY_PLAN_REVISION_KEY = "workflow.auto_confirm_plan_revision"


def valid_preference_key(key: object) -> bool:
    return isinstance(key, str) and len(key) <= 96 and _KEY.fullmatch(key) is not None


class InvalidPreference(ValueError):
    """A user-facing validation error."""


@dataclass(frozen=True)
class UserPreference:
    key: str
    content: str
    updated_at: str
    common: bool = False

    @classmethod
    def from_item(cls, item: Item) -> UserPreference:
        return cls(item.key, item.value["content"], item.value["updated_at"], item.value.get("common") is True)


@dataclass(frozen=True)
class UserPreferenceStore:
    store: BaseStore
    user_id: int

    @property
    def namespace(self) -> tuple[str, str]:
        return ("preferences", str(self.user_id))

    @staticmethod
    def _validate_key(key: str) -> None:
        if not valid_preference_key(key):
            raise InvalidPreference("偏好键须使用小写英文分组和名称，例如 git.feature_branch_prefix。")

    async def get(self, key: str) -> UserPreference | None:
        self._validate_key(key)
        item = await self.store.aget(self.namespace, key)
        return UserPreference.from_item(item) if item is not None else None

    async def list(self) -> list[UserPreference]:
        namespace = self.namespace
        entries: dict[str, UserPreference] = {}
        offset = 0
        while True:
            items = await self.store.asearch(namespace, limit=_PAGE_SIZE, offset=offset)
            for item in items:
                if item.namespace == namespace:
                    entries[item.key] = UserPreference.from_item(item)
            if len(items) < _PAGE_SIZE:
                return sorted(entries.values(), key=lambda entry: entry.key)
            offset += len(items)

    async def save(
        self, key: str, content: str, *, common: bool | None = None, secret_terms: Iterable[str] = ()
    ) -> UserPreference:
        self._validate_key(key)
        content = content.strip()
        if not content or len(content) > 400 or len(content.splitlines()) != 1:
            raise InvalidPreference("请把一条偏好写成单行，长度为 1 到 400 字符。")
        if detect_credential(f"{key}\n{content}", secret_terms):
            raise InvalidPreference("偏好含有疑似凭据，未保存。")
        if common is None:
            previous = await self.get(key)
            common = previous.common if previous else False
        entry = UserPreference(key, content, datetime.now(UTC).isoformat(), common)
        await self.store.aput(
            self.namespace, key, {"content": entry.content, "updated_at": entry.updated_at, "common": common},
            index=False,
        )
        return entry

    async def delete(self, key: str) -> None:
        self._validate_key(key)
        await self.store.adelete(self.namespace, key)


def render_preferences(entries: Iterable[UserPreference]) -> str:
    """Render preferences/<user_id>/preference.md, keeping each bullet whole."""
    sections: dict[str, list[str]] = {heading: [] for heading in (*_HEADINGS.values(), "其他")}
    for entry in sorted(entries, key=lambda entry: entry.key):
        if entry.key == LEGACY_PLAN_REVISION_KEY:
            continue
        sections[_HEADINGS.get(entry.key.split(".", 1)[0], "其他")].append(f"- {entry.content}\n")

    parts = ["# 用户偏好\n"]
    for heading, bullets in sections.items():
        if bullets:
            parts.append(f"\n## {heading}\n\n")
            parts.extend(bullets)
    return "".join(parts)


class TurnPreferences:
    """One lazy preference read shared by the agents in a single turn."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: int | None = None
        self._body = ""
        self._loaded: set[str] = set()
        self._unread: dict[str, UserPreference] = {}
        self._read: dict[str, str] = {}
        self._failed = False

    def checkpoint(self) -> dict[str, str]:
        """Only keys and revisions survive an approval pause."""
        return dict(self._read)

    def restore(self, saved: object) -> None:
        if isinstance(saved, dict):
            self._read = {k: v for k, v in saved.items() if valid_preference_key(k) and isinstance(v, str)}

    def _prepare(self, entries: list[UserPreference]) -> None:
        previous, self._read = self._read, {}
        for entry in sorted(entries, key=lambda item: (not item.common, item.key)):
            if entry.key == LEGACY_PLAN_REVISION_KEY:
                continue
            section = ("\n" if self._body else "") + f"{entry.key}:\n{entry.content}"
            if len(self._body) + len(section) <= PREFERENCE_CONTEXT_MAX_CHARS:
                self._body += section
                self._loaded.add(entry.key)
            elif previous.get(entry.key) == entry.updated_at:
                self._read[entry.key] = entry.updated_at
            else:
                self._unread[entry.key] = entry

    def can_read(self, key: object) -> bool:
        return isinstance(key, str) and key in self._unread

    async def load(self, store: BaseStore | None, user_id: int | None) -> str | None:
        if store is None or user_id is None:
            return None
        async with self._lock:
            if self._owner is None:
                try:
                    entries = await UserPreferenceStore(store, user_id).list()
                    self._prepare(entries)
                except Exception:  # noqa: BLE001 - preferences must not block the turn
                    logging.getLogger(__name__).warning("加载用户偏好失败（本轮继续）")
                    self._failed = True
                self._owner = user_id
            if self._owner != user_id or self._failed:
                return "本轮偏好不可用，禁止调用 get_user_preferences。"
            read = "\n\n本轮已按需读取的 key:\n" + "\n".join(self._read) if self._read else ""
            directory = "\n".join(self._unread) or "（无）"
            return f"{self._body or '（无自动加载的偏好）'}{read}\n\n未加载的 key:\n{directory}"

    def lookup(self, user_id: int, key: str | None) -> dict:
        """Consume a chapter without yielding between checking and claiming it."""
        if self._owner != user_id or self._failed:
            return {"status": "unavailable", "error": "本轮偏好不可用，请停止查询。"}
        if key is None:
            return {"status": "directory", "keys": list(self._unread), "entries": []}
        if key in self._loaded or key in self._read:
            return {"status": "already_loaded", "message": "本轮已提供全文，禁止重复查询。", "entries": []}
        entry = self._unread.pop(key, None)
        if entry is None:
            return {"status": "unknown", "error": "目录中没有此 key，禁止猜测或重试。", "entries": []}
        self._read[key] = entry.updated_at
        return {"status": "read", "entries": [asdict(entry)]}
