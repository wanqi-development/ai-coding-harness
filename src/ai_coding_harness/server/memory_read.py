"""Read a published repository index or one of its catalog entries without a checkout."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from ai_coding_harness.agent.memory_state import RefreshAttempt
from ai_coding_harness.agent.middleware.repo_memory_pack import (
    MemoryDocument,
    document_entries,
    document_path_for_access,
    normalize_relative_path,
)
from ai_coding_harness.backends.composite import memory_path, memory_store_key
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import has_repository_access

from .memory_publication import published_text, read_publication

logger = logging.getLogger(__name__)

ReadStatus = Literal["empty", "initializing", "ready", "refreshing", "stale", "conflict", "unavailable"]
_NOTICES = {
    "empty": "该仓库尚未初始化记忆。",
    "initializing": "仓库记忆正在初始化。",
    "ready": "",
    "refreshing": "仓库记忆正在刷新，以下为同一目标分支的旧版。",
    "stale": "仓库记忆刷新尚未成功，以下为同一目标分支的旧版。",
    "conflict": "目标分支与共享仓库记忆基准不一致。",
    "unavailable": "仓库记忆暂不可用。",
}


@dataclass(frozen=True, slots=True)
class MemoryRead:
    status: ReadStatus
    path: str = ""
    content: str | None = None
    documents: tuple[MemoryDocument, ...] = ()
    base_ref: str | None = None
    commit_sha: str | None = None
    refreshed_at: str | None = None
    missing: bool = False
    can_initialize: bool = False

    @property
    def notice(self):
        return "仓库记忆文档不存在或已移出目录。" if self.missing else _NOTICES[self.status]

    def model_text(self, *, attempt: RefreshAttempt | None = None, block=None):
        prefix = ""
        if attempt and attempt.timed_out:
            prefix = "本轮仓库记忆刷新超时，本轮不再重试。"
            if attempt.trigger == "branch":
                prefix += "如需重建，可在下一轮明确要求手动重建仓库记忆。"
        if self.content is None:
            return prefix + self.notice + "请直接核验代码。"
        notice = _NOTICES["stale"] if attempt and attempt.failed and self.status == "ready" else self.notice
        text = self.content if block is None else block
        return prefix + notice + "请核验相关代码。\n" + text if notice else text


def claim_expired(state, timeout):
    # Only claims created before the migration use the old chat timeout.
    expiry = state.claim_expires_at or state.updated_at + timedelta(seconds=timeout + 60)
    return expiry <= datetime.now(UTC)


async def _state(database, session, binding):
    async with database.session() as db:
        if not await has_repository_access(db, session, binding):
            raise PermissionError
        return await dao.get_memory_state(db, repository_id=binding.repository_id)


async def _content(store, state, result, index, requested):
    publication = await read_publication(store, index, state.repository_id)
    if (not publication or publication.base_ref != state.base_ref or publication.commit != state.commit_sha
            or publication.version > state.version
            or (state.status != "ready" and publication.version == state.version)):
        return None
    text = await published_text(store, publication, index)
    if not text:
        return None
    entries = document_entries(text)
    if requested is None:
        result = replace(result, content=text, documents=entries)
    else:
        root = result.path.removesuffix("/index.md")
        try:
            path = document_path_for_access(root, requested).removeprefix(root + "/")
        except ValueError:
            path = ""
        if not path or path not in {entry.path for entry in entries}:
            result = replace(result, missing=True, path="")
        else:
            key = index.removesuffix("index.md") + normalize_relative_path(path)
            detail = await published_text(store, publication, key)
            result = replace(result, path=path, content=detail, missing=detail is None)
    # Store and business metadata can live in separate databases. A same-SHA
    # manual publication can replace the catalog while a detail is being read.
    if publication == await read_publication(store, index, state.repository_id):
        return result
    return None


async def read_latest(service, session, session_repo_id, requested=None) -> MemoryRead:
    unavailable = MemoryRead("unavailable")
    try:
        if (not session.user_id or session.request_actor_id not in (None, session.user_id)
                or session.runtime_settings and session.runtime_settings.user_id != session.user_id
                or type(session_repo_id) is not int):
            return unavailable
        scoped = session.for_repository(session_repo_id)
        binding, repo = scoped.target_binding, scoped.repo
        settings = service.settings_for(scoped)
        path = memory_path(repo.platform.value, repo.owner, repo.repo, settings.memories_prefix)
        index = memory_store_key(repo.platform.value, repo.owner, repo.repo)
        for _ in range(2):
            state = await _state(service.database, scoped, binding)
            if state is None:
                return MemoryRead("empty", path, can_initialize=True)
            base = await service.read_base(scoped)
            if base != state.base_ref:
                return MemoryRead("conflict", can_initialize=state.config_user_id == scoped.user_id)
            if not state.commit_sha:
                status = {"pending": "empty", "initializing": "initializing"}.get(state.status, "unavailable")
                retry = state.status != "initializing" or claim_expired(state, settings.model_primary_timeout_seconds)
                return MemoryRead(status, path, base_ref=base, can_initialize=retry)
            status = {"ready": "ready", "refreshing": "refreshing", "failed": "stale"}[state.status]
            info = MemoryRead(status, path, base_ref=base, commit_sha=state.commit_sha,
                              refreshed_at=state.refreshed_at.isoformat())
            result = await _content(service.store, state, info, index, requested)
            current = await _state(service.database, scoped, binding)
            if (result and current and (current.version, current.status, current.commit_sha, current.base_ref)
                    == (state.version, state.status, state.commit_sha, base)):
                return result
    except Exception as exc:  # noqa: BLE001 - fail closed without logging credentials or Store data
        logger.warning("memory_read unavailable: %s", type(exc).__name__)
    return unavailable
