"""Refresh PR facts once before a new conversation run, without entering a workspace."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from ai_coding_harness.core.codeplatform import Platform
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import has_repository_access
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.server.pull_tracking import PullTracker, _number, _timestamp
from ai_coding_harness.tools.pr_client import PrLookupError, pull_state, pulls_or_raise

logger = logging.getLogger(__name__)

_PAGE_SIZE = 100
_OVERLAP = timedelta(minutes=5)
_RECHECK_CLOSED = timedelta(hours=1)
_REPO_TIMEOUT = 10
_TURN_TIMEOUT = 15


async def _resolve_base(tracker, state):
    repo = tracker.repo
    base = tracker.settings.default_branch_for(repo.platform).strip()
    if not base:
        data = await tracker.client.get_repo(owner=repo.owner, repo=repo.repo)
        base = str(data.get("default_branch") or "").strip()
        if not base or data.get("error"):
            raise PrLookupError("无法核验仓库默认分支。")
    elif not state or state.base_ref != base:
        # A typo in the user's setting must not invalidate the published snapshot.
        data = await tracker.client.get_branch(owner=repo.owner, repo=repo.repo, branch=base)
        if data.get("name") != base or data.get("error"):
            raise PrLookupError("无法核验仓库目标分支。")
    return base


async def _page(tracker, page):
    # GitHub filters state=merged locally after pagination. Count raw pages instead.
    rows = await pulls_or_raise(
        tracker.client, tracker.repo, state="all", limit=_PAGE_SIZE, page=page,
        sort="updated", direction="desc",
    )
    if not isinstance(rows, list) or any(not isinstance(row, dict) or _number(row) <= 0 for row in rows):
        raise PrLookupError("PR 分页响应无效。")
    return rows


def _needs_detail(tracker, raw):
    state = pull_state(raw)
    if state == "closed" and tracker.repo.platform == Platform.GITHUB:
        return "merged_at" not in raw and "merged" not in raw
    return state == "unknown" or (state == "merged" and not (raw.get("base") or {}).get("ref"))


async def _refresh_known(tracker, known, started, first):
    # Reuse recent list snapshots. Older active pulls still need an exact lookup
    # even when they fall outside the discovery window or listing failed.
    recent = {_number(raw): raw for raw in first}
    success = True
    due = [row for row in known.values() if row.state != "merged" or not row.base_ref]
    for row in sorted(due, key=lambda item: item.state != "open"):
        if row.state == "closed" and row.last_synced_at and row.last_synced_at > started - _RECHECK_CLOSED:
            continue
        raw = recent.get(row.number)
        try:
            if raw and not _needs_detail(tracker, raw):
                known[row.number] = await tracker.record(raw)
            else:
                _, known[row.number] = await tracker.lookup(row.number)
        except PrLookupError:
            success = False
    return success


async def _record_candidate(tracker, raw, number, previous, base):
    state = pull_state(raw)
    if (previous and previous.state == "merged" and previous.base_ref
            and (previous.merge_commit_sha or not raw.get("merge_commit_sha"))
            and (previous.merged_at or not raw.get("merged_at"))):
        return
    if _needs_detail(tracker, raw):
        raw = await tracker._fetch(number)
        state = pull_state(raw)
    if state == "merged" and not (raw.get("base") or {}).get("ref"):
        raise PrLookupError("缺少合并目标分支。")
    if previous is not None:
        if previous.state != state or state == "merged":
            await tracker.record(raw)
    elif state == "merged" and raw["base"]["ref"] == base:
        await tracker.record(raw, source=dao.PR_SOURCE_EXTERNAL)


async def _scan(tracker: PullTracker, known, base, cursor, started, first):
    # Gitee has no reliable updated-time cutoff, so always traverse every page.
    cutoff = cursor - _OVERLAP if cursor and tracker.repo.platform == Platform.GITHUB else None
    seen = set()
    latest = last = None
    page = 1
    while True:
        rows = first if page == 1 else await _page(tracker, page)
        for raw in rows:
            number = _number(raw)
            if number in seen:
                raise PrLookupError("PR 分页重复。")
            seen.add(number)
            updated = _timestamp(raw.get("updated_at"))
            if not updated or (last and updated > last):
                cutoff = None
            if updated:
                latest = max(latest, updated) if latest else updated
            last = updated
            await _record_candidate(tracker, raw, number, known.get(number), base)
        if len(rows) < _PAGE_SIZE or (cutoff and last and last < cutoff):
            return min(latest, started) if latest else started
        page += 1


class TurnPullSync:
    def __init__(self, database, manager):
        self._database = database
        self._manager = manager
        self._runs = OrderedDict()
        self._slots = asyncio.Semaphore(3)

    async def run(self, session) -> bool:
        if not getattr(session, "user_id", None) or not getattr(session, "repositories", None):
            return False
        if getattr(session, "runtime_settings", None) and session.runtime_settings.user_id != session.user_id:
            return False
        logical_id = current_logical_run.get()
        if logical_id:
            key = (session.db_id, logical_id)
            if key in self._runs:
                return False
            self._runs[key] = None
            if len(self._runs) > 1024:
                self._runs.popitem(last=False)
        unique = {binding.repository_id: binding for binding in session.repositories.values()}
        try:
            async with asyncio.timeout(_TURN_TIMEOUT):
                await asyncio.gather(*(self._guarded(session, binding) for binding in unique.values()))
        except TimeoutError:
            logger.warning("本轮仓库 PR 检查超时，未完成的仓库下轮重试")
        return True

    async def _guarded(self, session, binding):
        try:
            async with self._slots, asyncio.timeout(_REPO_TIMEOUT):
                await self._sync(session, binding)
        except Exception as exc:  # noqa: BLE001 - optional, never log remote payloads
            logger.warning("仓库 PR 检查未完成 repository_id=%s error=%s", binding.repository_id, type(exc).__name__)

    async def _sync(self, session, binding):
        started = datetime.now(UTC)
        rid = binding.repository_id
        async with self._database.session() as db:
            if not await has_repository_access(db, session, binding):
                return
            state = await dao.get_memory_state(db, repository_id=rid)
            rows = await dao.list_pull_requests(
                db, platform=binding.platform, owner=binding.owner, repo=binding.name,
            )
        scoped = session.for_repository(binding.id)
        # Background discovery has no task/session attribution or Store side effects.
        tracker = replace(self._manager.workspaces.pull_tracker(scoped), session_id=None, store=None)
        known = {row.number: row for row in rows}
        if not tracker.repo.token:
            return
        try:
            base = await _resolve_base(tracker, state)
            first = await _page(tracker, 1)
        except Exception:
            await _refresh_known(tracker, known, started, ())
            raise
        success = await _refresh_known(tracker, known, started, first)
        async with self._database.session() as db:
            if not await has_repository_access(db, session, binding, lock=True):
                return
            state = await dao.ensure_memory_base(db, repository_id=rid, user_id=session.user_id, base_ref=base)
        until = await _scan(tracker, known, base, state.pr_scanned_until, started, first)
        if not success:
            raise PrLookupError("已登记 PR 核验不完整。")
        async with self._database.session() as db:
            if await has_repository_access(db, session, binding, lock=True):
                await dao.advance_memory_scan(
                    db, repository_id=rid, base_ref=base, version=state.version, until=until,
                )
