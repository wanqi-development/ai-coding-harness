"""Refresh a single requested pull and record its facts without listing the repository."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from weakref import WeakValueDictionary

import httpx
from deepagents.backends import StoreBackend
from langgraph.store.base import BaseStore
from sqlalchemy.exc import IntegrityError

from ai_coding_harness.backends.composite import (
    MEMORIES_NAMESPACE,
    memory_document_store_key,
    memory_store_key,
)
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import RepoSpec
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import PullRequest
from ai_coding_harness.server.pr_workspace import PullSyncResult, pull_head, sync_pull_workspace
from ai_coding_harness.tools.pr_client import PrClient, PrLookupError, pull_state, pull_summary

logger = logging.getLogger(__name__)
# A repo's two memory documents must be reconciled together in a worker.
_memory_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _timestamp(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _number(raw: dict) -> int:
    try:
        return int(raw.get("number") or 0)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class PullTracker:
    settings: Settings
    database: Database
    repo: RepoSpec
    session_id: int
    client: PrClient
    store: BaseStore | None = None
    runtime: Any = None
    repo_url: str = ""
    repo_dir: str | None = None

    async def lookup(self, number: int) -> tuple[dict, PullRequest]:
        """Read the exact PR in this session's repository; refresh the local mirror."""
        try:
            raw = await self.client.get_pull(owner=self.repo.owner, repo=self.repo.repo, number=number)
        except httpx.HTTPError as exc:
            raise PrLookupError(f"无法核对 PR #{number} 的平台状态，请稍后重试。") from exc
        if not isinstance(raw, dict) or raw.get("error") or _number(raw) != number:
            raise PrLookupError(f"无法核对本仓库的 PR #{number}。")
        state = pull_state(raw)
        if state not in {"open", "closed", "merged"}:
            raise PrLookupError(f"PR #{number} 的平台状态不明确，请稍后重试。")
        return raw, await self.record(raw)

    async def record(
        self, raw: dict, *, source: str = dao.PR_SOURCE_UNKNOWN,
        plan_id: int | None = None, mark_synced: bool = False,
    ) -> PullRequest:
        number = _number(raw)
        if number <= 0:
            raise PrLookupError("平台返回的 PR 编号无效。")
        summary = pull_summary(raw)
        head_ref, head_sha = pull_head(raw)
        base = raw.get("base")
        fields = {
            "platform": self.repo.platform.value, "owner": self.repo.owner, "repo": self.repo.repo,
            "number": number, "title": str(raw.get("title") or "").strip(),
            "state": pull_state(raw), "url": summary["url"],
            "author": summary["author"], "head_ref": head_ref, "head_sha": head_sha,
            "base_ref": str(base.get("ref") or "") if isinstance(base, dict) else "",
            "source": source, "session_id": self.session_id, "plan_id": plan_id,
            "remote_created_at": _timestamp(raw.get("created_at")),
            "remote_updated_at": _timestamp(raw.get("updated_at")),
            "mark_synced": mark_synced and bool(head_sha),
        }
        try:
            async with self.database.session() as db:
                row = await dao.upsert_pull_request(db, **fields)
        except IntegrityError:
            # A concurrent lookup or creation may have inserted the same PR first.
            async with self.database.session() as db:
                row = await dao.upsert_pull_request(db, **fields)
        if self.store is not None:
            try:
                await self._sync_memory(raw)
            except Exception:
                logger.exception("同步 PR #%s 的仓库记忆失败", number)
        return row

    async def observe(self, raw: dict) -> None:
        """An explicit read remains available if the mirror or memory store fails."""
        if pull_state(raw) == "unknown":
            return
        try:
            await self.record(raw)
        except Exception:
            logger.exception("更新 PR 镜像失败：#%s", _number(raw))

    async def sync_workspace(self, raw: dict, pull_id: int) -> PullSyncResult:
        if self.runtime is None or self.repo_dir is None:
            return PullSyncResult(False, "当前工作区不可用，无法继续此 PR。", pull=raw)
        result = await sync_pull_workspace(
            self.runtime, repo_url=self.repo_url,
            repo_dir=self.repo_dir, pull=raw,
        )
        if not result.ok:
            return result
        try:
            async with self.database.session() as db:
                await dao.mark_pull_synced(db, pull_id=pull_id, head_sha=pull_head(raw)[1])
        except Exception:
            logger.exception("PR 工作区已同步但同步水位保存失败：#%s", _number(raw))
        return result

    async def _sync_memory(self, raw: dict) -> None:
        from ai_coding_harness.agent.middleware.context_inject import now_stamp
        from ai_coding_harness.agent.middleware.repo_memory_pack import ensure_memory_pack
        from ai_coding_harness.server.repo_memory_sync import sync_repo_memory

        platform, owner, repo = self.repo.platform.value, self.repo.owner, self.repo.repo
        prefix = self.settings.memories_prefix
        index = memory_store_key(platform, owner, repo, prefix)
        path = memory_document_store_key(platform, owner, repo, "history/changes.md", prefix)
        backend = StoreBackend(store=self.store, namespace=lambda _: MEMORIES_NAMESPACE)
        now = now_stamp()
        async with _memory_locks.setdefault(index, asyncio.Lock()):
            await ensure_memory_pack(backend, index_path=index, owner=owner, repo=repo, now=now)
            await sync_repo_memory(
                backend, path, index_path=index, owner=owner, repo=repo, pulls=(raw,),
                now=now, partial=True,
            )
