"""Refresh PR facts once before a new conversation run, without entering a workspace."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import has_repository_access
from ai_coding_harness.tools.pr_client import PrLookupError

logger = logging.getLogger(__name__)

_RECHECK_CLOSED = timedelta(hours=1)
_REPO_TIMEOUT = 10
_TURN_TIMEOUT = 15


def sync_result(reason=None):
    return {"checked_at": datetime.now(UTC).isoformat(), "reason": reason,
            "failed": [] if not reason else None, "verified": []}


class TurnPullSync:
    def __init__(self, database, manager):
        self._database = database
        self._manager = manager
        self._slots = asyncio.Semaphore(3)

    async def run(self, session):
        unique = {b.repository_id: b for b in session.repositories.values()}
        results = {rid: sync_result("timeout") for rid in unique}

        async def check(rid, binding):
            try:
                async with self._slots, asyncio.timeout(_REPO_TIMEOUT):
                    results[rid] = await self._sync(session, binding, results[rid]["verified"])
            except Exception as exc:  # noqa: BLE001 - isolate repository failures without exposing payloads
                results[rid]["reason"] = "timeout" if isinstance(exc, TimeoutError) else "unavailable"
                results[rid]["checked_at"] = datetime.now(UTC).isoformat()
            if results[rid]["reason"]:
                logger.warning("PR sync repository_id=%s reason=%s", rid, results[rid]["reason"])

        try:
            async with asyncio.timeout(_TURN_TIMEOUT):
                await asyncio.gather(*(check(rid, binding) for rid, binding in unique.items()))
        except TimeoutError:
            logger.warning("本轮仓库 PR 检查超时")
        return results

    async def _sync(self, session, binding, verified):
        async with self._database.session() as db:
            if not await has_repository_access(db, session, binding):
                return sync_result("access")
            rows = await dao.list_pull_requests(
                db, platform=binding.platform, owner=binding.owner, repo=binding.name,
                tracking_since=datetime.now(UTC) - _RECHECK_CLOSED,
            )
        if not rows:
            return sync_result()
        scoped = session.for_repository(binding.id)
        tracker = replace(self._manager.workspaces.pull_tracker(scoped), session_id=None, store=None)
        result = sync_result()
        # Keep completed checks even when the repository or turn deadline cancels this loop.
        result["verified"] = verified
        for row in sorted(rows, key=lambda item: item.state != "open"):
            try:
                _, updated = await tracker.lookup(row.number)
                if updated.id != row.id:
                    raise PrLookupError("PR 记录已变化。")
                result["verified"].append(row.id)
            except Exception:  # noqa: BLE001 - isolate bad PRs in the same repository
                result["failed"].append(row.id)
                result["reason"] = "lookup_failed"
        result["checked_at"] = datetime.now(UTC).isoformat()
        return result
