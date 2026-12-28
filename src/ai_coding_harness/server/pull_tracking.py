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
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ai_coding_harness.backends.composite import (
    MEMORIES_NAMESPACE,
    memory_document_store_key,
)
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import RepoSpec, parse_pr_url, parse_repo_url
from ai_coding_harness.core.tool_errors import BindingError
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao.pull_requests import PullConflict
from ai_coding_harness.db.models import PullRequest, WorkTask
from ai_coding_harness.server.pr_workspace import PullSyncResult, pull_head, sync_pull_workspace
from ai_coding_harness.session.context import Session, require_repository_access
from ai_coding_harness.tools.pr_client import PrClient, PrLookupError, pull_state, pull_summary

logger = logging.getLogger(__name__)
# Serialize independent PR history edits within this worker.
_memory_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


async def resolve_pull_repository(
    database: Database, session: Session, binding_id: int | None, source: str | None = None,
) -> tuple[Session, int | None]:
    """Resolve only authorized session repositories, without an implicit default platform."""
    candidates = [b for b in session.repositories.values() if binding_id is None or b.id == binding_id]
    number = None
    if source is not None:
        text = source.strip()
        explicit = "://" in text
        # Parse a shorthand path with the same grammar but leave its platform unconstrained.
        url = text if explicit else "https://gitee.com/" + text.lstrip("/")
        try:
            platform, owner, name, number = parse_pr_url(url)
        except ValueError:
            try:
                platform, owner, name = parse_repo_url(url)
            except ValueError as exc:
                raise BindingError("PR_QUERY_FAILED", "无法解析仓库地址或 PR 链接。") from exc
        if number is not None and number <= 0:
            raise BindingError("PR_QUERY_FAILED", "PR 编号必须为正整数。")
        candidates = [
            b for b in candidates if (not explicit or b.platform == platform.value)
            and (b.owner, b.name) == (owner.lower(), name.lower())
        ]
    if not candidates:
        raise BindingError("REPOSITORY_MISMATCH", "目标仓库未绑定到当前会话，或与指定的仓库编号不一致。")
    if len(candidates) != 1:
        raise BindingError("REPOSITORY_REQUIRED", "无法唯一确定 PR 所属仓库，请指定 session_repo_id。",
                           session_repo_ids=sorted(b.id for b in candidates))
    binding, = candidates
    await require_repository_access(database, session, binding)
    return session.for_repository(binding.id), number


def _timestamp(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
        return stamp if stamp.tzinfo else None
    except ValueError:
        return None


def _number(raw: dict) -> int:
    try:
        return int(raw.get("number") or 0)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class PullTracker:
    settings: Settings | None
    database: Database
    repo: RepoSpec
    session_id: int | None
    client: PrClient
    store: BaseStore | None = None
    runtime: Any = None
    repo_url: str = ""
    repo_dir: str | None = None

    async def _fetch(self, number: int) -> dict:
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
        return raw

    async def lookup(self, number: int) -> tuple[dict, PullRequest]:
        raw = await self._fetch(number)
        return raw, await self.record(raw)

    async def record(
        self, raw: dict, *, source: str = dao.PR_SOURCE_UNKNOWN,
        plan_id: int | None = None, mark_synced: bool = False,
    ) -> PullRequest:
        number = _number(raw)
        if number <= 0:
            raise PrLookupError("平台返回的 PR 编号无效。")
        if pull_state(raw) not in {"open", "closed", "merged"}:
            raise PrLookupError("平台返回的 PR 状态无效。")
        summary = pull_summary(raw)
        head_ref, head_sha = pull_head(raw)
        base = raw.get("base")
        target = base.get("repo") if isinstance(base, dict) else None
        full_name = target.get("full_name") if isinstance(target, dict) else None
        if full_name and str(full_name).lower() != f"{self.repo.owner}/{self.repo.repo}".lower():
            raise PrLookupError("PR 的目标仓库与当前仓库不匹配。")
        fields = {
            "platform": self.repo.platform.value, "owner": self.repo.owner, "repo": self.repo.repo,
            "number": number, "title": str(raw.get("title") or "").strip(),
            "state": pull_state(raw), "url": summary["url"],
            "author": summary["author"], "head_ref": head_ref, "head_sha": head_sha,
            "base_ref": str(base.get("ref") or "") if isinstance(base, dict) else "",
            "source": source, "session_id": self.session_id, "plan_id": plan_id,
            "remote_created_at": _timestamp(raw.get("created_at")),
            "remote_updated_at": _timestamp(raw.get("updated_at")),
            "merged_at": _timestamp(raw.get("merged_at")),
            "merge_commit_sha": str(raw.get("merge_commit_sha") or "").strip() or None,
            "mark_synced": mark_synced and bool(head_sha),
        }
        for attempt in range(3):
            try:
                async with self.database.session() as db:
                    row = await dao.upsert_pull_request(db, **fields)
                    if (row.state != fields["state"] or (row.remote_updated_at and fields["remote_updated_at"]
                            and row.remote_updated_at > fields["remote_updated_at"])):
                        raise PrLookupError(f"PR #{number} 快照已过期，保留原状态。")
                break
            except PullConflict as exc:
                # The transaction has released its locks before any network I/O.
                check = await self._fetch(number)
                if (attempt == 2 or pull_state(check) != fields["state"] or pull_head(check) != pull_head(raw)):
                    raise PrLookupError(f"PR #{number} 两次核验结果不一致，保留原状态。") from exc
                fields["confirmed_version"] = exc.version
                fields["remote_updated_at"] = _timestamp(check.get("updated_at"))
            except IntegrityError as exc:
                if attempt == 2:
                    raise PrLookupError(f"PR #{number} 登记冲突。") from exc
            except ValueError as exc:
                raise PrLookupError(str(exc)) from exc
        if self.store is not None and self.settings is not None:
            try:
                await self._sync_history(raw)
            except Exception:
                logger.exception("同步 PR #%s 的历史记录失败", number)
        return row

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

    async def _sync_history(self, raw: dict) -> None:
        from ai_coding_harness.agent.middleware.context_inject import now_stamp
        from ai_coding_harness.server.repo_memory_sync import sync_repo_memory

        platform, owner, repo = self.repo.platform.value, self.repo.owner, self.repo.repo
        prefix = self.settings.memories_prefix
        path = memory_document_store_key(platform, owner, repo, "history/changes.md", prefix)
        backend = StoreBackend(store=self.store, namespace=lambda _: MEMORIES_NAMESPACE)
        now = now_stamp()
        async with _memory_locks.setdefault(path, asyncio.Lock()):
            await sync_repo_memory(
                backend, path, owner=owner, repo=repo, pulls=(raw,),
                now=now, partial=True,
            )


def needs_pull_check(result, pull_id):
    """Absent turn data requires fresh verification (e.g. an archive request)."""
    if result is None:
        return True
    failed = result["failed"]
    return pull_id not in result["verified"] and (failed is None or pull_id in failed)


async def refresh_task_pulls(
    database, session, *, task_id=None, plan_id=None, factory=None, settings=None, turn=None, binding_id=None,
):
    """Compensate failed checks for decisions, or verify a single explicit write target."""
    async with database.session() as db:
        if task_id is None:
            task_id = await db.scalar(select(WorkTask.id).where(
                WorkTask.session_id == session.db_id, WorkTask.plan_id == plan_id,
            ))
            if task_id is None:
                return None
        task = await dao.get_task_by_id(db, session=session, task_id=task_id)
        if not task or task.status != "active":
            return None
        links = {r.session_repo_id: r.pull_request_id for r in task.repositories}
        if plan_id and len(links) < 2:
            return links  # Single-repository plan completion depends on steps, not its PR.
        pending = []
        for row in task.repositories:
            if binding_id is not None and row.session_repo_id != binding_id:
                continue
            if row.pull_request_id is None:
                continue
            pull = row.pull
            scoped = session.for_repository(row.session_repo_id)
            repo = scoped.repo
            if not pull or not repo or (pull.platform, pull.repo_owner.lower(), pull.repo_name.lower()) != (
                repo.platform.value, repo.owner.lower(), repo.repo.lower(),
            ):
                raise ValueError("任务关联的 PR 与仓库不一致。")
            if pull.state != "merged":
                rid = scoped.target_binding.repository_id
                result = turn.pull_sync.get(rid) if turn else None
                if needs_pull_check(result, pull.id):
                    pending.append((scoped, pull.number, pull.id, result))
    for scoped, number, pull_id, result in pending:
        lock = turn.pull_locks.setdefault(pull_id, asyncio.Lock()) if turn else asyncio.Lock()
        async with lock:
            if not needs_pull_check(result, pull_id):
                continue
            if factory:
                tracker = factory(scoped)
            else:
                from ai_coding_harness.tools.git import build_git_client

                if settings is None:
                    raise ValueError("无法核验 PR，缺少平台配置。")
                tracker = PullTracker(settings, database, scoped.repo, scoped.db_id, build_git_client(settings, scoped.repo))
            try:
                async with asyncio.timeout(10):
                    _, refreshed = await tracker.lookup(number)
            except Exception as exc:
                raise ValueError(f"无法核验关联 PR #{number} 的平台状态。") from exc
            if refreshed.id != pull_id:
                raise ValueError("PR 关联已变化，请重新核验。")
            if result is not None:
                result["verified"].append(pull_id)
    return links
