"""First-use initialization and merge-driven repository memory updates. The caller's workspace and task stay untouched."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import shlex
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import PurePosixPath
from time import perf_counter

from ai_coding_harness.agent.profiles import ORCHESTRATE_FORM
from ai_coding_harness.backends.composite import MEMORIES_NAMESPACE, memory_store_key
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import has_repository_access
from ai_coding_harness.safety.credential_pii import credential_terms

from .memory_draft import Draft, generate_documents, render_documents
from .memory_increment import is_ancestor, revise_documents
from .memory_publication import (
    Publication,
    intact,
    publication_store,
    publish_documents,
    read_publication,
)
from .memory_snapshot import _SHA, read_snapshot

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _RefreshLog:
    """Only emit internal identifiers, validated commits and fixed labels."""

    trigger: str
    started: float = field(default_factory=perf_counter)
    repository_id: int | None = None
    stage: str = "access"
    mode: str = "none"
    base: str | None = None
    target: str | None = None
    pulls: dict[int, int] = field(default_factory=dict)
    processed: tuple[int, ...] = ()

    def emit(self, status):
        def sha(value):
            return value if isinstance(value, str) and _SHA.fullmatch(value) else "-"

        failed = status in {"failed", "timeout", "cancelled", "unavailable", "conflict"}
        quiet = status == "idle" or self.mode == "cached"
        level = logging.WARNING if failed else logging.DEBUG if quiet else logging.INFO
        logger.log(
            level,
            "repository_memory repository_id=%s trigger=%s mode=%s status=%s base_commit=%s target_commit=%s "
            "pending_count=%d pending_prs=%s processed_count=%d processed_prs=%s duration_ms=%d failure_stage=%s",
            self.repository_id, self.trigger, self.mode, status, sha(self.base), sha(self.target),
            len(self.pulls), list(islice(self.pulls.values(), 20)), len(self.processed),
            [self.pulls[i] for i in self.processed[:20]], int((perf_counter() - self.started) * 1000),
            self.stage if failed else "-",
        )


async def _covered_pulls(sandbox, directory, commit, pulls):
    # Only acknowledge merges demonstrably present in this frozen snapshot.
    candidates = {p.id: p.merge_commit_sha for p in pulls if _SHA.fullmatch(p.merge_commit_sha or "")}
    covered = []
    ids = list(candidates)
    for offset in range(0, len(ids), 100):
        batch = ids[offset:offset + 100]
        script = f"cd {shlex.quote(str(directory))} || exit 1\n" + "".join(
            f"if git merge-base --is-ancestor {candidates[i]} {commit} 2>/dev/null; then echo {i}; fi\n"
            for i in batch
        )
        result = await sandbox.run(script, timeout=timedelta(seconds=20))
        if result.exit_code == 0:
            found = set(result.stdout.splitlines())
            covered.extend(i for i in batch if str(i) in found)
    return tuple(covered)


async def _refresh_mode(sandbox, directory, old, commit, pending, covered):
    if len(covered) != len(pending):
        # A known future merge means the remote tracking branch is behind. A new
        # snapshot cannot yet cover it. Missing IDs and rebases require a rebuild.
        for pull in pending:
            sha = pull.merge_commit_sha or ""
            if (pull.id not in covered and _SHA.fullmatch(sha)
                    and await is_ancestor(sandbox, directory, commit, sha)):
                raise ValueError("远端目标分支尚未包含合并提交。")
        return "rebuild"
    if old == commit:
        return "covered"
    if not await is_ancestor(sandbox, directory, old, commit):
        return "rebuild"
    previous = await _covered_pulls(sandbox, directory, old, pending)
    return "covered" if len(previous) == len(pending) else "incremental"


class RepositoryMemoryService:
    def __init__(self, *, database, store, workspaces, model_for, settings_for):
        self.database = database
        self.store = store
        self.workspaces = workspaces
        self.model_for = model_for
        self.settings_for = settings_for

    async def ensure_initialized(self, session, runtime, role: str) -> str:
        """Run outside the parent LangGraph callback, conversation and tool contexts."""
        try:
            return await self._initialize(session, runtime, role)
        except Exception:  # noqa: BLE001 - optional enrichment must not abort the turn
            return "unavailable"

    async def published_status(self, session, runtime):
        """Read-only fallback for a failed refresh or a reviewer without automatic injection."""
        try:
            binding = session.target_binding
            settings = self.settings_for(session)
            if (not binding or not session.user_id or not session.repo
                    or session.runtime_settings and session.runtime_settings.user_id != session.user_id):
                return "unavailable"
            async with self.database.session() as db:
                if not await has_repository_access(db, session, binding):
                    return "unavailable"
                state = await dao.get_memory_state(db, repository_id=binding.repository_id)
            if not state or not state.commit_sha:
                return "unavailable"
            repo = session.repo
            base = settings.default_branch_for(repo.platform).strip()
            if not base:
                async with asyncio.timeout(settings.model_primary_timeout_seconds):
                    base, _ = await self.workspaces.resolve_repository_base(session, runtime)
            if state.base_ref != base:
                return "conflict"
            index = memory_store_key(repo.platform.value, repo.owner, repo.repo)
            item = await self.store.aget(MEMORIES_NAMESPACE, index)
            if not item or not item.value.get("content"):
                return "unavailable"
            return "ready" if state.status == "ready" else "stale"
        except Exception as exc:  # noqa: BLE001 - never inject an unverified version
            logger.warning("memory_read unavailable: %s", type(exc).__name__)
            return "unavailable"

    async def refresh_manual(self, session, runtime, *, role):
        """A Coding request always verifies a fresh target snapshot, even without a PR."""
        result = {
            "status": "unavailable", "updated": False, "base_ref": None, "commit_sha": None,
            "changes": {"added": [], "modified": [], "removed": []},
        }
        if (role != ORCHESTRATE_FORM or not session.user_id or not session.target_binding
                or session.request_actor_id not in (None, session.user_id)):
            return {**result, "reason": "仅 Coding 主控可以刷新当前会话已授权仓库的共享记忆。"}
        try:
            status = await self._run(session, runtime, role, manual=result)
            result["status"] = status
            if status != "ready":
                result["reason"] = {
                    "conflict": "目标分支与共享仓库记忆基准不一致，请先统一配置。",
                    "busy": "仓库记忆正在更新或已有更新完成，请稍后再核验。",
                }.get(status, "会话、账号或目标仓库未获授权。")
            else:
                result.pop("reason", None)
        except TimeoutError:
            result["reason"] = "核验超时，尚未确认发布成功。"
        except Exception:  # noqa: BLE001 - never reveal raw model, Git or Store errors
            result.setdefault("reason", "无法核验当前用户的仓库配置和权限。")
        return result

    async def refresh_pending(self, session, runtime, role):
        """Process independent outstanding merges even if today's remote listing failed."""
        slots = asyncio.Semaphore(3)

        async def refresh(binding):
            try:
                scoped = session.for_repository(binding.id)
                return await self._run(scoped, runtime, role, incremental=True, slots=slots)
            except Exception:  # noqa: BLE001 - isolate repositories
                return "unavailable"

        bindings = {b.repository_id: b for b in session.repositories.values()}
        return dict(zip(bindings, await asyncio.gather(*(refresh(b) for b in bindings.values())), strict=True))

    async def _initialize(self, session, runtime, role):
        return await self._run(session, runtime, role)

    async def _run(self, session, runtime, role, *, incremental=False, manual=None, slots=None):
        trace = _RefreshLog("manual" if manual is not None else "merge" if incremental else "initial")
        status = "failed"
        try:
            trace.repository_id = getattr(session.target_binding, "repository_id", None)
            timeout = self.settings_for(session).model_primary_timeout_seconds
            trace.stage = "queue"
            async with asyncio.timeout(timeout), slots or nullcontext():
                status = await asyncio.create_task(
                    self._update(session, runtime, role, trace, incremental=incremental, manual=manual),
                    context=contextvars.Context(),
                )
            return status
        except TimeoutError:
            status = "timeout"
            raise
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            trace.emit(status)

    async def _update(self, session, runtime, role, trace, *, incremental, manual):
        trace.stage = "access"
        binding = session.target_binding
        if not binding or not session.user_id or not session.repo:
            return "unavailable"
        if session.runtime_settings and session.runtime_settings.user_id != session.user_id:
            return "unavailable"
        rid = binding.repository_id
        settings = self.settings_for(session)
        repo = session.repo
        index = memory_store_key(repo.platform.value, repo.owner, repo.repo)
        base = settings.default_branch_for(repo.platform).strip()
        async with self.database.session() as db:
            if not await has_repository_access(db, session, binding):
                return "unavailable"
            state = await dao.get_memory_state(db, repository_id=rid)
            trace.base = state.commit_sha if state else None
            if incremental:
                # Never initialize every attached repository just because a turn started.
                if not state or not state.commit_sha or not await dao.pending_memory_pulls(db, repository_id=rid):
                    return "idle"
                base = base or state.base_ref
        if manual is not None:
            manual.update(base_ref=base or None, reason="无法获取目标分支快照，请核对目标分支和仓库读取权限。")
        trace.stage = "resolve_base"
        commit = None
        if not base:
            base, commit = await self.workspaces.resolve_repository_base(session, runtime)
            if manual is not None:
                manual.update(base_ref=base, commit_sha=commit)
        if state and state.base_ref != base and (incremental or state.config_user_id != session.user_id):
            return "conflict"
        if manual is None and not incremental and state and state.base_ref == base and state.commit_sha:
            trace.stage = "read_index"
            item = await self.store.aget(MEMORIES_NAMESPACE, index)
            if item and item.value.get("content"):
                trace.mode = "cached"
                return "stale" if state.status in {"failed", "refreshing"} else "ready"
        trace.stage = "resolve_base"
        if not incremental and commit is None:
            base, commit = await self.workspaces.resolve_repository_base(session, runtime)

        if manual is not None:
            configured = settings.default_branch_for(repo.platform).strip()
            if not base or (configured and configured != base) or not _SHA.fullmatch(commit or ""):
                raise ValueError("未核验目标分支。")
            manual.update(base_ref=base, commit_sha=commit, reason="无法领取发布权限，请检查仓库绑定或稍后重试。")
        trace.target = commit
        trace.stage = "claim"
        timeout = settings.model_primary_timeout_seconds
        async with self.database.session() as db:
            if not await has_repository_access(db, session, binding, lock=True):
                return "unavailable"
            row = await dao.get_memory_state(db, repository_id=rid, lock=True)
            if manual is not None and row and (not state or row.version != state.version):
                return "busy"
            if incremental and (not row or row.base_ref != base or row.version != state.version):
                return "busy"
            if row and row.status in ("initializing", "refreshing"):
                if row.updated_at > datetime.now(UTC) - timedelta(seconds=timeout + 60):
                    return "busy"
                await dao.finish_memory_update(db, repository_id=rid, version=row.version)
            if not incremental:
                row = await dao.ensure_memory_base(db, repository_id=rid, user_id=session.user_id, base_ref=base)
                if row.commit_sha and (not state or not state.commit_sha or state.version != row.version):
                    return "ready"
            recovering = row.status == "failed"
            pending = await dao.pending_memory_pulls(db, repository_id=rid)
            if incremental and not pending:
                return "idle"
            trace.pulls = {p.id: p.number for p in pending}
            old = row.commit_sha
            trace.base = old
            version = await dao.begin_memory_update(db, repository_id=rid, base_ref=base, version=row.version)
        try:
            async with asyncio.timeout(timeout):
                trace.stage = "receipt"
                receipt = await read_publication(self.store, index, rid)
                if (manual is None and recovering and receipt and receipt.base_ref == base and receipt.previous == old
                        and (receipt.commit != old or set(receipt.covered).intersection(p.id for p in pending))):
                    # The independent Store transaction succeeded before the business DB was interrupted.
                    if receipt.version >= version or not await intact(self.store, receipt):
                        raise ValueError("无法核对上次发布结果。")
                    matched = {
                        p.id: p.merge_commit_sha for p in pending
                        if p.id in receipt.covered and receipt.covered[p.id] == p.merge_commit_sha
                    }
                    trace.mode = "recovery"
                    trace.target = receipt.commit
                    await self._finish(session, trace, version, receipt.commit, matched)
                    return "ready"

                if incremental:
                    trace.stage = "resolve_base"
                    actual, commit = await self.workspaces.resolve_repository_base(session, runtime)
                    if actual != base or not _SHA.fullmatch(commit):
                        raise ValueError("仓库目标分支已变化。")
                trace.target = commit
                trace.stage = "coverage"
                directory = PurePosixPath(settings.sandbox_project_dir) / binding.checkout_subdir
                sandbox = runtime.sandbox
                verified = set(await _covered_pulls(sandbox, directory, commit, pending))
                covered = {p.id: p.merge_commit_sha for p in pending if incremental or p.id in verified}
                docs = None
                if incremental:
                    mode = await _refresh_mode(sandbox, directory, old, commit, pending, verified)
                    trace.mode = mode
                    if mode == "covered":
                        trace.stage = "acknowledge"
                        trace.target = old
                        await self._finish(session, trace, version, old, covered)
                        return "ready"
                    if (mode == "incremental" and receipt and receipt.commit == old
                            and receipt.base_ref == base and await intact(self.store, receipt)):
                        trace.stage = "revise"
                        docs = await revise_documents(
                            sandbox, directory, old, commit, receipt.draft.documents,
                            self.model_for(role, session.user_id), credential_terms(settings, repo),
                        )
                if docs is None:
                    trace.mode = "rebuild" if incremental else "full"
                    trace.stage = "snapshot"
                    if manual is not None:
                        manual["reason"] = "读取目标提交或分析仓库资料失败，未发布新记忆。"
                    model = self.model_for(role, session.user_id)
                    terms = credential_terms(settings, repo)
                    snapshot = await read_snapshot(sandbox, directory, commit, model, terms)
                    if manual is not None:
                        manual["reason"] = "生成记忆或校验代码证据失败，未发布新记忆。"
                    trace.stage = "generate"
                    docs = await generate_documents(model, snapshot, terms)
                trace.stage = "render"
                files = await render_documents(repo, docs, commit)
                publication = Publication(
                    repository_id=rid, version=version, base_ref=base, previous=old, commit=commit,
                    covered=covered, draft=Draft(documents=docs), digests={},
                )
                if manual is not None:
                    manual["reason"] = "发布未确认，请检查权限、合并状态或存储服务后重试。"
                    if (receipt and old == commit == receipt.commit and receipt.base_ref == base
                            and receipt.draft == publication.draft and await intact(self.store, receipt)):
                        trace.mode = "unchanged"
                        trace.stage = "acknowledge"
                        await self._finish(session, trace, version, commit, covered)
                        return "ready"
                trace.stage = "publish"
                changes = await self._finish(session, trace, version, commit, covered, files, index, publication)
                if manual is not None:
                    manual.update(updated=True, changes=changes)
                return "ready"
        except (Exception, asyncio.CancelledError):
            async with self.database.session() as db:
                row = await dao.get_memory_state(db, repository_id=rid, lock=True)
                if row and row.version == version and row.status in ("initializing", "refreshing"):
                    await dao.finish_memory_update(db, repository_id=rid, version=version)
            raise

    async def _finish(self, session, trace, version, commit, covered, files=None, index=None, publication=None):
        changes = None
        binding = session.target_binding
        async with self.database.session() as db:
            if not await has_repository_access(db, session, binding, lock=True):
                raise ValueError("仓库授权已变化。")
            # The row lock and generation fence remain held until the Store batch is durable.
            await dao.finish_memory_update(
                db, repository_id=binding.repository_id, version=version, commit_sha=commit,
                covered_pull_ids=tuple(covered), expected_merges=covered,
            )
            if files is not None:
                async with publication_store(self.store, self.settings_for(session), db) as store:
                    changes = await publish_documents(store, files, index, publication)
        # The business transaction must have committed before reporting any PR as processed.
        trace.processed = tuple(covered)
        return changes
