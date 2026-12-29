"""First-use initialization and target-branch repository memory updates. The caller's workspace and task stay untouched."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections import OrderedDict
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from time import perf_counter

from ai_coding_harness.agent.memory_state import RefreshAttempt
from ai_coding_harness.agent.profiles import ORCHESTRATE_FORM
from ai_coding_harness.backends.composite import memory_store_key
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
from .memory_read import MemoryRead, claim_expired, read_latest
from .memory_snapshot import _SHA, read_snapshot

logger = logging.getLogger(__name__)

_STAGES = {
    "access": "会话与仓库授权核验", "queue": "等待刷新", "resolve_base": "获取目标分支快照",
    "read_index": "读取索引", "receipt": "核验发布记录", "claim": "领取发布权限",
    "fetch": "拉取目标提交", "ancestry": "核验提交历史", "revise": "增量更新或校验代码证据",
    "snapshot": "读取目标提交或分析仓库资料", "generate": "生成记忆或校验代码证据",
    "render": "校验记忆文档和索引", "publish": "发布仓库记忆", "acknowledge": "确认发布结果",
}


def _failure_reason(attempt):
    if attempt.status == "conflict":
        return "目标分支与共享仓库记忆基准不一致。"
    if attempt.status == "busy":
        return "仓库记忆正在更新或已有更新完成。"
    stage = _STAGES.get(attempt.stage, "仓库记忆刷新")
    outcome = "超时" if attempt.timed_out else "失败"
    if attempt.stage in {"publish", "acknowledge"}:
        return f"{stage}{outcome}，尚未确认发布成功。"
    return f"{stage}{outcome}，未发布新记忆。"


@dataclass(slots=True)
class _RefreshLog:
    """Only emit internal identifiers, validated commits and fixed labels."""

    trigger: str
    published: bool = False
    started: float = field(default_factory=perf_counter)
    repository_id: int | None = None
    stage: str = "access"
    mode: str = "none"
    base: str | None = None
    target: str | None = None
    base_ref: str | None = None
    version: int | None = None
    reused: RefreshAttempt | None = None

    def outcome(self, status):
        if self.reused:
            return self.reused
        return RefreshAttempt(
            trigger=self.trigger, status="unavailable" if status in {"failed", "timeout"} else status,
            mode=self.mode, stage=self.stage, base_ref=self.base_ref, target_sha=self.target,
            version=self.version, timed_out=status == "timeout", updated=self.published,
        )

    def emit(self, status):
        def sha(value):
            return value if isinstance(value, str) and _SHA.fullmatch(value) else "-"

        failed = status in {"failed", "timeout", "cancelled", "unavailable", "conflict", "busy"}
        quiet = status == "idle" or self.mode == "cached"
        level = logging.WARNING if failed else logging.DEBUG if quiet else logging.INFO
        logger.log(
            level,
            "repository_memory repository_id=%s trigger=%s mode=%s status=%s base_commit=%s target_commit=%s "
            "duration_ms=%d failure_stage=%s",
            self.repository_id, self.trigger, self.mode, status, sha(self.base), sha(self.target),
            int((perf_counter() - self.started) * 1000), self.stage if failed else "-",
        )


def _platform_client(settings, repo):
    from ai_coding_harness.tools.git import build_git_client

    return build_git_client(settings, repo)


def _baseline(state):
    if state is None:
        return None
    return state.base_ref, state.commit_sha, state.version, state.status


async def remote_target(client, repo, configured):
    """Read the platform branch tip without fetching a checkout."""
    coordinates = {"owner": repo.owner, "repo": repo.repo}
    base = configured
    if not base:
        data = await client.get_repo(**coordinates)
        if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("default_branch"), str):
            raise ValueError("无法核验默认分支。")
        base = data["default_branch"].strip()
    if not base:
        raise ValueError("仓库没有可用的默认分支。")
    data = await client.get_branch(**coordinates, branch=base)
    if not isinstance(data, dict) or data.get("error") or data.get("name") != base:
        raise ValueError("无法核验目标分支。")
    commit = data.get("commit")
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if not isinstance(sha, str) or not _SHA.fullmatch(sha) or not sha.strip("0"):
        raise ValueError("无法核验目标提交。")
    return base, sha


class RepositoryMemoryService:
    def __init__(self, *, database, store, workspaces, model_for, settings_for):
        self.database = database
        self.store = store
        self.workspaces = workspaces
        self.model_for = model_for
        self.settings_for = settings_for
        self._defaults = OrderedDict()

    async def ensure_initialized(self, session, runtime, role: str, *, on_publish=None) -> str:
        """Run outside the parent LangGraph callback, conversation and tool contexts."""
        try:
            return await self._initialize(session, runtime, role, on_publish=on_publish)
        except Exception:  # noqa: BLE001 - optional enrichment must not abort the turn
            return "unavailable"

    def _remember_default(self, session, branch):
        key = (session.user_id, session.target_binding.repository_id)
        self._defaults[key] = (perf_counter(), branch)
        self._defaults.move_to_end(key)
        if len(self._defaults) > 256:
            self._defaults.popitem(last=False)

    async def read_base(self, scoped):
        """Reuse the verified default briefly. New turns still request a fresh remote tip."""
        settings = self.settings_for(scoped)
        repo = scoped.repo
        configured = settings.default_branch_for(repo.platform).strip()
        if configured:
            return configured
        key = (scoped.user_id, scoped.target_binding.repository_id)
        cached = self._defaults.get(key)
        if cached and perf_counter() - cached[0] < 60:
            return cached[1]
        async with asyncio.timeout(settings.model_primary_timeout_seconds):
            base, _ = await remote_target(_platform_client(settings, repo), repo, "")
        self._remember_default(scoped, base)
        return base

    async def read_index(self, session, session_repo_id: int) -> MemoryRead:
        return await read_latest(self, session, session_repo_id)

    async def read_document(self, session, session_repo_id: int, path: str) -> MemoryRead:
        return await read_latest(self, session, session_repo_id, path or "")

    async def conversation_index(self, turn, session_repo_id, role):
        """Only the first actual conversational use may start generation."""
        session, runtime = turn.base_workspace
        scoped = session.for_repository(session_repo_id)
        rid = scoped.target_binding.repository_id
        async with turn.memory_refresh.lock(rid):
            result = await self.read_index(session, session_repo_id)
            if not result.can_initialize or rid in turn.memory_refresh.attempts:
                return result
            # The attempt records any failure. Cancellation still propagates to the caller.
            with suppress(Exception):
                await self._run(scoped, runtime, role, turn=turn, on_publish=turn.events.memory_changed)
            return await self.read_index(session, session_repo_id)

    async def refresh_manual(self, session, runtime, *, role, force_rebuild=False, on_publish=None, turn=None):
        """Check a fresh target and reuse a trusted publication unless a rebuild was requested."""
        result = {
            "ok": False, "status": "unavailable", "updated": False, "base_ref": None, "commit_sha": None,
            "previous_sha": None, "duration_ms": 0, "mode": "none",
            "changes": {"added": [], "modified": [], "removed": []},
        }
        if (role != ORCHESTRATE_FORM or not session.user_id or not session.target_binding
                or session.request_actor_id not in (None, session.user_id)):
            return {**result, "reason": "仅 Coding 主控可以刷新当前会话已授权仓库的共享记忆。"}
        rid = session.target_binding.repository_id
        lock = turn.memory_refresh.lock(rid) if turn else None
        before = turn.memory_refresh.attempts.get(rid) if turn else None
        async with lock or nullcontext():
            # Waiting behind a read alone does not establish a fresh target.
            joined = turn is not None and turn.memory_refresh.attempts.get(rid) is not before
            try:
                await self._run(
                    session, runtime, role, manual=result, force_rebuild=force_rebuild, on_publish=on_publish,
                    turn=turn, waiting=joined,
                )
            except Exception:  # noqa: BLE001 - only return the fixed stage description from _run
                result.setdefault("reason", "无法核验当前用户的仓库配置和权限。")
        return result

    async def refresh_changed(self, session, runtime, role, *, on_publish=None, turn=None):
        """Compare initialized repositories to their remote target tips, independently of PRs."""
        slots = asyncio.Semaphore(3)

        async def refresh(binding):
            rid = binding.repository_id
            try:
                async with turn.memory_refresh.lock(rid) if turn else nullcontext():
                    if turn and rid in turn.memory_refresh.attempts:
                        return turn.memory_refresh.attempts[rid].status
                    scoped = session.for_repository(binding.id)
                    return await self._run(
                        scoped, runtime, role, automatic=True, slots=slots, on_publish=on_publish, turn=turn,
                    )
            except Exception:  # noqa: BLE001 - isolate repositories
                if turn:
                    turn.memory_refresh.unavailable(rid)
                return "unavailable"

        bindings = {b.repository_id: b for b in session.repositories.values()}
        return dict(zip(bindings, await asyncio.gather(*(refresh(b) for b in bindings.values())), strict=True))

    async def _initialize(self, session, runtime, role, *, on_publish=None):
        return await self._run(session, runtime, role, on_publish=on_publish)

    async def _run(
        self, session, runtime, role, *, automatic=False, manual=None, force_rebuild=False, slots=None, on_publish=None,
        turn=None, waiting=False,
    ):
        trace = _RefreshLog("manual" if manual is not None else "branch" if automatic else "initial")
        status = "failed"
        try:
            trace.repository_id = getattr(session.target_binding, "repository_id", None)
            prior = turn.memory_refresh.attempts.get(trace.repository_id) if turn else None
            timeout = self.settings_for(session).model_primary_timeout_seconds
            trace.stage = "queue"
            async with asyncio.timeout(timeout), slots or nullcontext():
                status = await asyncio.create_task(
                    self._update(session, runtime, role, trace, manual=manual, force_rebuild=force_rebuild,
                                 prior=prior, waiting=waiting),
                    context=contextvars.Context(),
                )
            if trace.published and on_publish is not None:
                on_publish(trace.repository_id)
            return status
        except TimeoutError:
            status = "timeout"
            raise
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            attempt = trace.outcome(status)
            # A turn-start skip for an unpublished repository leaves first use available.
            if turn and trace.repository_id and not (status == "idle" and not trace.target):
                turn.memory_refresh.attempts[trace.repository_id] = attempt
            if manual is not None:
                manual.update(
                    ok=status == "ready", status=attempt.status if attempt.failed else status,
                    mode=attempt.mode if attempt.failed else trace.mode, previous_sha=trace.base,
                    base_ref=attempt.base_ref, commit_sha=attempt.target_sha,
                    stage=attempt.stage, timed_out=attempt.timed_out, reused=trace.reused is not None,
                    duration_ms=int((perf_counter() - trace.started) * 1000),
                )
                if attempt.failed:
                    manual["reason"] = _failure_reason(attempt)
                elif trace.reused:
                    manual["message"] = "本轮已完成该版本的仓库记忆核验，复用原结果。"
                    manual["completed_mode"] = attempt.mode
            trace.emit(status)

    async def _update(self, session, runtime, role, trace, *, manual, force_rebuild, prior, waiting):
        automatic = trace.trigger == "branch"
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
            if prior and prior.failed:
                trace.reused = prior
                trace.mode, trace.stage, trace.target = prior.mode, prior.stage, prior.target_sha
                return prior.status
            state = await dao.get_memory_state(db, repository_id=rid)
            trace.base = state.commit_sha if state else None
            # Never initialize every attached repository just because a turn started.
            if automatic and (not state or not state.commit_sha):
                return "idle"
        trace.base_ref = base or None
        trace.stage = "resolve_base"
        commit = None
        if (waiting and prior and state and state.status == "ready" and prior.version == state.version
                and prior.base_ref == state.base_ref and prior.target_sha == state.commit_sha
                and (not base or base == prior.base_ref) and (not force_rebuild or prior.full)):
            # Concurrent callers share the leader's verified target. Later calls resolve a fresh tip.
            base, commit = prior.base_ref, prior.target_sha
        elif automatic:
            client = _platform_client(settings, repo)
            if not base:
                self._defaults.pop((session.user_id, rid), None)
            base, commit = await remote_target(client, repo, base)
            if not settings.default_branch_for(repo.platform).strip():
                self._remember_default(session, base)
        elif not base and manual is None and state and state.commit_sha:
            base = await self.read_base(session)
        elif not base:
            base, commit = await self.workspaces.resolve_repository_base(session, runtime)
        trace.base_ref = base
        if state and state.base_ref != base:
            if state.config_user_id != session.user_id:
                return "conflict"
            if automatic:
                # Only actual use or a manual request may initialize the owner's new baseline.
                return "idle"
        if trace.trigger == "initial" and state and state.base_ref == base and state.commit_sha:
            trace.stage = "read_index"
            result = await self.read_index(session, binding.id)
            trace.mode = "cached"
            return result.status
        trace.stage = "resolve_base"
        if commit is None:
            base, commit = await self.workspaces.resolve_repository_base(session, runtime)

        configured = settings.default_branch_for(repo.platform).strip()
        if not base or (configured and configured != base) or not _SHA.fullmatch(commit or "") or not commit.strip("0"):
            raise ValueError("未核验目标分支。")
        trace.base_ref = base
        if not configured:
            self._remember_default(session, base)
        trace.target = commit
        unchanged = False
        same_attempt = (prior and prior.target_sha == commit and prior.base_ref == base
                        and state and prior.version == state.version)
        if ((not force_rebuild or (same_attempt and prior.full)) and state and state.status == "ready"
                and state.base_ref == base and state.commit_sha == commit):
            trace.stage = "receipt"
            receipt = await read_publication(self.store, index, rid)
            unchanged = (
                receipt is not None and receipt.base_ref == base and receipt.commit == commit
                and receipt.version <= state.version and await intact(self.store, receipt, index)
            )
        trace.stage = "claim"
        timeout = settings.model_primary_timeout_seconds
        async with self.database.session() as db:
            if not await has_repository_access(db, session, binding, lock=not unchanged):
                return "unavailable"
            row = await dao.get_memory_state(db, repository_id=rid, lock=not unchanged)
            if automatic or manual is not None:
                # The remote and Store checks above ran outside the transaction.
                if _baseline(row) != _baseline(state):
                    return "busy"
                if unchanged:
                    trace.mode = "unchanged"
                    trace.version = row.version
                    if same_attempt:
                        trace.reused = prior
                    return "idle" if automatic else "ready"
            if row and row.status in ("initializing", "refreshing"):
                if not claim_expired(row, timeout):
                    return "busy"
                await dao.finish_memory_update(db, repository_id=rid, version=row.version)
            if not automatic:
                row = await dao.ensure_memory_base(db, repository_id=rid, user_id=session.user_id, base_ref=base)
                if row.commit_sha and (not state or not state.commit_sha or state.version != row.version):
                    return "ready"
            recovering = row.status == "failed"
            old = row.commit_sha
            trace.base = old
            version = await dao.begin_memory_update(db, repository_id=rid, base_ref=base, version=row.version)
            trace.version = version
        try:
            async with asyncio.timeout(timeout):
                trace.stage = "receipt"
                receipt = await read_publication(self.store, index, rid)
                if receipt and receipt.version >= version:
                    raise ValueError("仓库记忆发布版本已变化。")
                if (not force_rebuild and recovering and receipt and receipt.base_ref == base
                        and receipt.previous == old and receipt.commit == commit
                        and await intact(self.store, receipt, index)):
                    # A separate Store transaction may have committed before the business DB.
                    trace.mode = "recovery"
                    await self._finish(session, trace, version, commit)
                    if manual is not None:
                        manual["updated"] = True
                    return "ready"

                directory = PurePosixPath(settings.sandbox_project_dir) / binding.checkout_subdir
                sandbox = runtime.sandbox
                docs = None
                if old and not force_rebuild:
                    trusted = (receipt and receipt.base_ref == base and receipt.commit == old
                               and await intact(self.store, receipt, index))
                    if old == commit and trusted:
                        trace.mode = "unchanged"
                        await self._finish(session, trace, version, old)
                        return "ready"
                    if automatic:
                        # Manual requests already fetched and pinned the snapshot above.
                        trace.stage = "fetch"
                        actual = await self.workspaces.resolve_repository_base(session, runtime)
                        if actual != (base, commit):
                            raise ValueError("拉取结果与固定目标分支或提交不符。")
                    trace.stage = "ancestry"
                    if trusted and await is_ancestor(sandbox, directory, old, commit):
                        trace.mode = "incremental"
                        trace.stage = "revise"
                        docs = await revise_documents(
                            sandbox, directory, old, commit, receipt.draft.documents,
                            self.model_for(role, session.user_id), credential_terms(settings, repo),
                        )
                if docs is None:
                    trace.mode = "forced" if force_rebuild else "rebuild" if state and state.commit_sha else "initial"
                    trace.stage = "snapshot"
                    model = self.model_for(role, session.user_id)
                    terms = credential_terms(settings, repo)
                    snapshot = await read_snapshot(sandbox, directory, commit, model, terms)
                    trace.stage = "generate"
                    docs = await generate_documents(model, snapshot, terms)
                trace.stage = "render"
                files = await render_documents(repo, docs, commit)
                publication = Publication(
                    repository_id=rid, version=version, base_ref=base, previous=old, commit=commit,
                    draft=Draft(documents=docs), digests={},
                )
                if (force_rebuild and receipt and old == commit == receipt.commit and receipt.base_ref == base
                        and receipt.draft == publication.draft and await intact(self.store, receipt, index)):
                    trace.stage = "acknowledge"
                    await self._finish(session, trace, version, commit)
                    return "ready"
                trace.stage = "publish"
                changes = await self._finish(session, trace, version, commit, files, index, publication)
                if manual is not None:
                    manual.update(updated=True, changes=changes)
                return "ready"
        except (Exception, asyncio.CancelledError):
            async with self.database.session() as db:
                row = await dao.get_memory_state(db, repository_id=rid, lock=True)
                if row and row.version == version and row.status in ("initializing", "refreshing"):
                    await dao.finish_memory_update(db, repository_id=rid, version=version)
            raise

    async def _finish(self, session, trace, version, commit, files=None, index=None, publication=None):
        changes = None
        binding = session.target_binding
        async with self.database.session() as db:
            if not await has_repository_access(db, session, binding, lock=True):
                raise ValueError("仓库授权已变化。")
            # The row lock and generation fence remain held until the Store batch is durable.
            await dao.finish_memory_update(
                db, repository_id=binding.repository_id, version=version, commit_sha=commit,
            )
            if files is not None:
                async with publication_store(self.store, self.settings_for(session), db) as store:
                    changes = await publish_documents(store, files, index, publication)
        # A cached result, a concurrent initializer or an unchanged manual check can also return ready.
        trace.published = files is not None or trace.mode == "recovery"
        return changes
