"""Account-scoped preferences and their Markdown representation."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from langgraph.store.base import BaseStore, Item

from ai_coding_harness.safety.redact import detect_credential

_KEY = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_PAGE_SIZE = 100
_HEADINGS = {"workflow": "需求协作", "git": "Git 与分支", "response": "沟通与输出"}
_MORE = "> 还有偏好未展示，可用 `get_user_preferences` 查询。"
PREFERENCE_CONTEXT_MAX_CHARS = 2000
LEGACY_PLAN_REVISION_KEY = "workflow.auto_confirm_plan_revision"


class InvalidPreference(ValueError):
    """A user-facing validation error."""


@dataclass(frozen=True)
class UserPreference:
    key: str
    content: str
    updated_at: str

    @classmethod
    def from_item(cls, item: Item) -> UserPreference:
        return cls(item.key, item.value["content"], item.value["updated_at"])


@dataclass(frozen=True)
class UserPreferenceStore:
    store: BaseStore
    user_id: int

    @property
    def namespace(self) -> tuple[str, str]:
        return ("preferences", str(self.user_id))

    @staticmethod
    def _validate_key(key: str) -> None:
        if len(key) > 96 or _KEY.fullmatch(key) is None:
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
        self, key: str, content: str, *, secret_terms: Iterable[str] = ()
    ) -> UserPreference:
        self._validate_key(key)
        content = content.strip()
        if not content or len(content) > 400 or len(content.splitlines()) != 1:
            raise InvalidPreference("请把一条偏好写成单行，长度为 1 到 400 字符。")
        if detect_credential(f"{key}\n{content}", secret_terms):
            raise InvalidPreference("偏好含有疑似凭据，未保存。")
        entry = UserPreference(key, content, datetime.now(UTC).isoformat())
        await self.store.aput(
            self.namespace, key, {"content": entry.content, "updated_at": entry.updated_at},
            index=False,
        )
        return entry

    async def delete(self, key: str) -> None:
        self._validate_key(key)
        await self.store.adelete(self.namespace, key)


def render_preferences(
    entries: Iterable[UserPreference], *, max_chars: int | None = None
) -> str:
    """Render preferences/<user_id>/preference.md, keeping each bullet whole."""
    sections: dict[str, list[str]] = {heading: [] for heading in (*_HEADINGS.values(), "其他")}
    for entry in sorted(entries, key=lambda entry: entry.key):
        if entry.key == LEGACY_PLAN_REVISION_KEY:
            continue
        sections[_HEADINGS.get(entry.key.split(".", 1)[0], "其他")].append(f"- {entry.content}\n")

    parts = ["# 用户偏好\n"]
    size = len(parts[0])
    for heading, bullets in sections.items():
        header = f"\n## {heading}\n\n"
        for bullet in bullets:
            addition = header + bullet
            if max_chars is not None and size + len(addition) + len(_MORE) + 2 > max_chars:
                return "".join(parts) + f"\n{_MORE}\n"
            parts.append(addition)
            size += len(addition)
            header = ""
    return "".join(parts)


class TurnPreferences:
    """One lazy preference read shared by the agents in a single turn."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._text: str | None = None

    async def load(self, store: BaseStore | None, user_id: int | None) -> str | None:
        if store is None or user_id is None:
            return None
        async with self._lock:
            if self._text is None:
                try:
                    entries = await UserPreferenceStore(store, user_id).list()
                    self._text = render_preferences(entries, max_chars=PREFERENCE_CONTEXT_MAX_CHARS) if entries else ""
                except Exception:  # noqa: BLE001 - preferences must not block the turn
                    logging.getLogger(__name__).warning("加载用户偏好失败（本轮继续）")
                    self._text = "本轮未能加载用户偏好，需要时用 get_user_preferences 重试。"
            return self._text
