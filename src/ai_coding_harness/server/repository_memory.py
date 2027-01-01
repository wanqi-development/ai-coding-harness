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
from uuid import uuid4

from ai_coding_harness.agent.memory_state import RefreshAttempt
from ai_coding_harness.agent.middleware.fallback import FallbackMiddleware
from ai_coding_harness.agent.profiles import ORCHESTRATE_FORM
from ai_coding_harness.backends.composite import memory_store_key
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.session_repositories import has_repository_access
from ai_coding_harness.safety.credential_pii import credential_terms

from .memory_basis import PriorMemory
from .memory_checkpoint import RepositoryCheckpoint
from .memory_diagnostics import failure_detail
from .memory_draft import render_documents
from .memory_graph import GenerationContext, build_generation_graph
from .memory_progress import Progress, current
from .memory_publication import (
    Publication,
    intact,
    publication_store,
    publish_documents,
    read_publication,
)
from .memory_read import MemoryRead, claim_expired, read_latest
from .memory_snapshot import _SHA
from .memory_timeout import MemoryModel, RefreshBudget, is_timeout

logger = logging.getLogger(__name__)

_STAGES = {
    "access": "会话与仓库授权核验", "queue": "等待刷新", "resolve_base": "核验远端目标分支及提交",
    "read_index": "读取索引", "receipt": "核验发布记录", "claim": "领取发布权限",
    "fetch": "拉取目标分支快照", "ancestry": "核验提交历史", "revise": "增量更新或校验代码证据",
    "snapshot": "读取目标提交或分析仓库资料", "generate": "生成记忆或校验代码证据",
    "overview": "汇总仓库证据及模块领域", "groups": "分组生成或校验记忆文档",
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
    refresh_id: str = field(default_factory=lambda: uuid4().hex)
    published: bool = False
    acknowledged: bool = False
    started: float = field(default_factory=perf_counter)
    repository_id: int | None = None
    stage: str = "access"
    mode: str = "none"
    base: str | None = None
    target: str | None = None
    base_ref: str | None = None
    version: int | None = None
    previous_available: bool | None = None
    reused: RefreshAttempt | None = None
    diagnostic: str = ""

    def progress(self, stage):
        self.stage = stage
        if progress := current.get():
            progress.send("running")

    def outcome(self, status):
        if self.reused:
            return self.reused
        return RefreshAttempt(
            trigger=self.trigger, status="unavailable" if status in {"failed", "timeout"} else status,
            mode=self.mode, stage=self.stage, base_ref=self.base_ref, target_sha=self.target,
            version=self.version, timed_out=status == "timeout", updated=self.published,
            previous_available=self.previous_available,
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
            "duration_ms=%d failure_stage=%s%s refresh_id=%s",
            self.repository_id, self.trigger, self.mode, status, sha(self.base), sha(self.target),
            int((perf_counter() - self.started) * 1000), self.stage if failed else "-", self.diagnostic, self.refresh_id,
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
    def __init__(self, *, database, store, workspaces, model_for, settings_for, fallback_for=None,
                 circuit_store=None, checkpointer=None):
        self.checkpointer = checkpointer
        self.generation = build_generation_graph()
        self.database = database
        self.store = store
        self.workspaces = workspaces
        self.model_for = model_for
        self.fallback_for = fallback_for
        self.circuit_store = circuit_store
        self.settings_for = settings_for
        self._defaults = OrderedDict()

    def generation_checkpoint(self, trace):
        if self.checkpointer is None:
            return None
        return RepositoryCheckpoint(
            self.database, self.checkpointer, trace.repository_id, trace.version, trace.base_ref, trace.base,
            refresh_id=trace.refresh_id,
        )

    async def _cleanup_checkpoint(self, trace):
        checkpoint = self.generation_checkpoint(trace)
        if checkpoint is None:
            return
        try:
            async with asyncio.timeout(3):
                await checkpoint.cleanup(trace.target)
        except Exception:  # noqa: BLE001 - publication is already durable
            logger.warning("仓库记忆恢复记录清理失败 repository_id=%s version=%s refresh_id=%s target_commit=%s",
                           trace.repository_id, trace.version, trace.refresh_id, trace.target)

    def _refresh_model(self, role, user_id, settings, slots):
        primary = self.model_for(role, user_id)
        fallback = self.fallback_for(role, user_id) if self.fallback_for else None
        router = None
        if fallback is not None:
            router = FallbackMiddleware(
                role=role, agent="repository_memory", user_id=user_id, fallback=fallback,
                circuit=self.circuit_store, circuit_threshold=settings.fallback_circuit_threshold,
                circuit_cooldown=settings.fallback_circuit_cooldown_seconds,
            )
        return MemoryModel(primary, settings.memory_model_timeout_seconds, slots, router=router)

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
        async with asyncio.timeout(settings.memory_branch_timeout_seconds):
            base, _ = await remote_target(_platform_client(settings, repo), repo, "")
        self._remember_default(scoped, base)
        return base

    async def read_index(self, session, session_repo_id: int) -> MemoryRead:
        return await read_latest(self, session, session_repo_id)

    async def read_document(self, session, session_repo_id: int, path: str) -> MemoryRead:
        return await read_latest(self, session, session_repo_id, path or "")

    async def conversation_index(self, turn, session_repo_id, role):
        """Only the first actual conversational use may start generation."""
        started = asyncio.get_running_loop().time()
        session, runtime = turn.base_workspace
        scoped = session.for_repository(session_repo_id)
        rid = scoped.target_binding.repository_id
        deadline = started + self.settings_for(scoped).memory_initial_timeout_seconds
        stage = "queue"
        try:
            async with asyncio.timeout_at(deadline) as queue, turn.memory_refresh.lock(rid):
                stage = "read_index"
                result = await self.read_index(session, session_repo_id)
                if (not result.can_initialize or rid in turn.memory_refresh.attempts
                        or turn.memory_refresh.manual_target == rid):
                    return result
                queue.reschedule(None)  # _run takes over the same deadline for generation and cleanup.
                # The attempt records any failure. Cancellation still propagates to the caller.
                with suppress(Exception):
                    await self._run(scoped, runtime, role, turn=turn, on_publish=turn.events.memory_changed, started=started)
                return await self.read_index(session, session_repo_id)
        except TimeoutError:
            turn.memory_refresh.attempts.setdefault(
                rid, RefreshAttempt(trigger="initial", status="unavailable", stage=stage, timed_out=True),
            )
            return MemoryRead("unavailable")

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
        try:
            await self._run(
                session, runtime, role, manual=result, force_rebuild=force_rebuild, on_publish=on_publish, turn=turn,
            )
        except Exception:  # noqa: BLE001 - only return the fixed stage description from _run
            result.setdefault("reason", "无法核验当前用户的仓库配置和权限。")
        return result

    async def refresh_changed(self, session, runtime, role, *, on_publish=None, turn=None):
        """Compare initialized repositories to their remote target tips, independently of PRs."""
        slots = asyncio.Semaphore(3)
        model_slots = turn.memory_refresh.model_slots if turn else asyncio.Semaphore(3)

        async def refresh(binding):
            rid = binding.repository_id
            if turn and turn.memory_refresh.manual_target == rid:
                return "idle"
            try:
                scoped = session.for_repository(binding.id)
                return await self._run(
                    scoped, runtime, role, automatic=True, slots=slots, on_publish=on_publish, turn=turn,
                    model_slots=model_slots,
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
        turn=None, started=None, model_slots=None,
    ):
        trace = _RefreshLog("manual" if manual is not None else "branch" if automatic else "initial")
        if started is None:
            started = asyncio.get_running_loop().time()
        status = "failed"
        progress = Progress(trace, getattr(getattr(turn, "events", None), "memory_progress", None))
        context = contextvars.Context()
        context.run(current.set, progress)
        try:
            trace.repository_id = getattr(session.target_binding, "repository_id", None)
            rid = trace.repository_id
            before = turn.memory_refresh.attempts.get(rid) if turn else None
            # First-use initialization already holds this lock while checking the index.
            lock = turn.memory_refresh.lock(rid) if turn and trace.trigger != "initial" else nullcontext()
            budget = RefreshBudget(self.settings_for(session), trace.trigger, force_rebuild, started)
            if model_slots is None:
                model_slots = turn.memory_refresh.model_slots if turn else asyncio.Semaphore(3)
            trace.stage = "queue"
            async with budget.timer, lock, slots or nullcontext():
                prior = turn.memory_refresh.attempts.get(rid) if turn else None
                if automatic and prior:
                    trace.reused = prior
                    status = prior.status
                    return status
                status = await asyncio.create_task(
                    self._update(session, runtime, role, trace, manual=manual, force_rebuild=force_rebuild,
                                 prior=prior, waiting=prior is not before, budget=budget, model_slots=model_slots),
                    context=context,
                )
            # Cleanup is best effort and must not time out an acknowledged publication.
            if trace.acknowledged:
                await self._cleanup_checkpoint(trace)
            if trace.published and on_publish is not None:
                on_publish(trace.repository_id)
            return status
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as exc:
            status = "timeout" if is_timeout(exc) else "failed"
            # Diagnostics must never replace the original refresh failure.
            with suppress(Exception):
                trace.diagnostic = failure_detail(exc)
            raise
        finally:
            attempt = trace.outcome(status)
            progress.send("published" if trace.published else status)
            if manual is not None:
                manual["progress"] = {"refresh_id": trace.refresh_id, **progress.counts}
            # A turn-start skip for an unpublished repository leaves first use available.
            if turn and trace.repository_id and not (status == "idle" and not trace.target):
                if trace.stage == "queue":
                    turn.memory_refresh.attempts.setdefault(trace.repository_id, attempt)
                else:
                    turn.memory_refresh.attempts[trace.repository_id] = attempt
            if manual is not None:
                manual.update(
                    ok=status == "ready", status=attempt.status if attempt.failed else status,
                    mode=attempt.mode if attempt.failed else trace.mode, previous_sha=trace.base,
                    base_ref=attempt.base_ref, commit_sha=attempt.target_sha,
                    stage=attempt.stage, timed_out=attempt.timed_out, reused=trace.reused is not None,
                    previous_available=attempt.previous_available,
                    duration_ms=int((perf_counter() - trace.started) * 1000),
                )
                if attempt.failed:
                    manual["reason"] = _failure_reason(attempt)
                    if attempt.previous_available:
                        manual["reason"] += "同分支旧版可用，内容可能过期。"
                    elif attempt.previous_available is False:
                        manual["reason"] += "没有可信旧版，请直接核验代码。"
                elif trace.reused:
                    manual["message"] = "本轮已完成该版本的仓库记忆核验，复用原结果。"
                    manual["completed_mode"] = attempt.mode
            trace.emit(status)

    async def _update(self, session, runtime, role, trace, *, manual, force_rebuild, prior, waiting, budget, model_slots):
        automatic = trace.trigger == "branch"
        trace.progress("access")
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
        if not state or not state.commit_sha:
            trace.previous_available = False
            if manual is not None and not force_rebuild:
                budget.switch(settings.memory_initial_timeout_seconds)
        trace.mode = "forced" if force_rebuild else "incremental" if trace.base else "initial"
        trace.base_ref = base or None
        if base and state and state.base_ref != base and state.config_user_id != session.user_id:
            trace.previous_available = False
            return "conflict"
        trace.progress("resolve_base")
        if trace.trigger == "initial" and state and state.commit_sha and not base:
            base = await self.read_base(session)
        if trace.trigger == "initial" and state and state.commit_sha and base == state.base_ref:
            trace.progress("read_index")
            result = await self.read_index(session, binding.id)
            trace.mode = "cached"
            return result.status
        if (waiting and prior and state and state.status == "ready" and prior.version == state.version
                and prior.base_ref == state.base_ref and prior.target_sha == state.commit_sha
                and (not base or base == prior.base_ref) and (not force_rebuild or prior.full)):
            # Concurrent callers share the leader's verified target. Later calls resolve a fresh tip.
            base, commit = prior.base_ref, prior.target_sha
        else:
            if not base:
                self._defaults.pop((session.user_id, rid), None)
            try:
                async with asyncio.timeout(settings.memory_branch_timeout_seconds):
                    base, commit = await remote_target(_platform_client(settings, repo), repo, base)
            except Exception:
                # With a configured branch we can verify a local publication without another platform request.
                if manual is not None and state and state.commit_sha and base:
                    previous = await self.read_index(session, binding.id)
                    trace.previous_available = bool(previous.content and previous.base_ref == base)
                raise
        trace.base_ref = base
        if state and state.base_ref != base:
            trace.previous_available = False
            if state.config_user_id != session.user_id:
                return "conflict"
            if automatic:
                # Only actual use or a manual request may initialize the owner's new baseline.
                return "idle"
            if manual is not None and state.commit_sha and not force_rebuild:
                trace.mode = "rebuild"
                budget.switch(settings.memory_rebuild_timeout_seconds)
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
            trace.progress("receipt")
            receipt = await read_publication(self.store, index, rid)
            unchanged = (
                receipt is not None and receipt.base_ref == base and receipt.commit == commit
                and receipt.version <= state.version and await intact(self.store, receipt, index)
            )
        trace.progress("claim")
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
                if not claim_expired(row, settings.model_primary_timeout_seconds):
                    return "busy"
                await dao.finish_memory_update(db, repository_id=rid, version=row.version)
            if not automatic:
                row = await dao.ensure_memory_base(db, repository_id=rid, user_id=session.user_id, base_ref=base)
                if row.commit_sha and (not state or not state.commit_sha or state.version != row.version):
                    return "ready"
            recovering = row.status == "failed"
            old = row.commit_sha
            trace.base = old
            version = await dao.begin_memory_update(
                db, repository_id=rid, base_ref=base, version=row.version, claim_expires_at=budget.claim_expires_at,
            )
            trace.version = version
        try:
            trace.progress("receipt")
            receipt = await read_publication(self.store, index, rid)
            if receipt and receipt.version >= version:
                raise ValueError("仓库记忆发布版本已变化。")
            if (not force_rebuild and recovering and receipt and receipt.base_ref == base
                    and receipt.previous == old and receipt.commit == commit
                    and await intact(self.store, receipt, index)):
                # A separate Store transaction may have committed before the business DB.
                trace.mode = "recovery"
                trace.progress("acknowledge")
                trace.previous_available = None
                await self._finish(session, trace, version, commit)
                if manual is not None:
                    manual["updated"] = True
                return "ready"

            directory = PurePosixPath(settings.sandbox_project_dir) / binding.checkout_subdir
            sandbox = runtime.sandbox
            trace.previous_available = bool(old and receipt and receipt.base_ref == base and receipt.commit == old
                                            and await intact(self.store, receipt, index))
            if not force_rebuild and old == commit and trace.previous_available:
                trace.mode = "unchanged"
                await self._finish(session, trace, version, old)
                return "ready"
            trace.progress("fetch")
            actual = await self.workspaces.resolve_repository_base(session, runtime)
            if actual != (base, commit):
                raise ValueError("拉取结果与固定目标分支或提交不符。")
            terms = credential_terms(settings, repo)
            prior = receipt.prior() if trace.previous_available else PriorMemory()

            async def rebuild():
                if trace.mode == "incremental":
                    trace.mode = "rebuild"
                    if manual is not None:
                        trace.progress("claim")
                        budget.switch(settings.memory_rebuild_timeout_seconds)
                        async with self.database.session() as db:
                            await dao.reschedule_memory_update(
                                db, repository_id=rid, version=version, claim_expires_at=budget.claim_expires_at,
                            )
                    trace.progress("generate")

            if old and not trace.previous_available and trace.mode == "incremental":
                await rebuild()
            else:
                trace.progress("revise" if trace.mode == "incremental" else "generate")
            context = GenerationContext(
                sandbox=sandbox, directory=str(directory),
                model=self._refresh_model(role, session.user_id, settings, model_slots),
                settings=settings, terms=terms, prior=prior, checkpoint=self.generation_checkpoint(trace),
                on_rebuild=rebuild, project_url=repo.web_url,
            )
            result = await self.generation.ainvoke({"commit": commit, "force": force_rebuild}, context=context)
            draft = result["draft"]
            if draft is None:
                if current.get().timed_out:
                    raise TimeoutError
                raise ValueError("仓库记忆出稿未全部通过校验。")
            trace.progress("render")
            files = await render_documents(repo, draft.as_documents(), commit)
            publication = Publication(
                repository_id=rid, version=version, base_ref=base, previous=old, commit=commit,
                draft=draft, digests={}, modules=result["plan"].analysis.modules, links=result["links"],
            )
            if (force_rebuild and receipt and old == commit == receipt.commit and receipt.base_ref == base
                    and receipt.draft == publication.draft and receipt.modules == publication.modules
                    and receipt.links == publication.links and await intact(self.store, receipt, index)):
                trace.progress("acknowledge")
                await self._finish(session, trace, version, commit)
                return "ready"
            trace.progress("publish")
            trace.previous_available = None  # A partial commit requires receipt reconciliation.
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
        trace.acknowledged = True
        trace.published = files is not None or trace.mode == "recovery"
        return changes
