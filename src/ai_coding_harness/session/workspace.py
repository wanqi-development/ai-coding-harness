"""Prepare turn-local workspaces inside an existing session sandbox."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any

from deepagents.backends import BackendProtocol
from langgraph.store.base import BaseStore
from sqlalchemy import select

from ai_coding_harness.backends.composite import build_composite_backend
from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao.session_repositories import RepositoryBinding, has_repository_access
from ai_coding_harness.db.models import PlanCheckout, PullRequest, WorkTaskRepository
from ai_coding_harness.safety.permissions import CommandSafety
from ai_coding_harness.sandbox.proxy import OpenSandboxProxy
from ai_coding_harness.server.plan_delivery import list_repository_stages, next_repository_stage
from ai_coding_harness.server.plan_worktree import (
    PlanWorktree,
    repository_base,
    repository_checkout_command,
)
from ai_coding_harness.server.task_git import TaskGit
from ai_coding_harness.session.context import Session, require_repository_access
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.user_runtime import settings_for_user
from ai_coding_harness.tools.repo_sync import BaseVersion, Notice, sync_base


def check_workspace_version(row, repository_id: int | None = None) -> None:
    """External PRs retain their own branch. Linked checkouts must use the task namespace."""
    if row.workspace_version != 1 or (
        repository_id is not None and row.branch and row.branch != f"harness/task-{row.task_id}-repo-{repository_id}"
    ):
        raise ValueError("历史工作区不支持自动初始化或接管，请使用新任务。")


def default_repo_dir(settings: Settings, session: Session) -> str:
    """Use a bound repository's checkout, or the sandbox project root before binding."""
    binding = getattr(session, "target_binding", None)
    root = PurePosixPath(settings.sandbox_project_dir)
    return (root / binding.checkout_subdir).as_posix() if binding is not None else root.as_posix()


@dataclass(frozen=True, slots=True)
class Workspace:
    """Live resources for one selected directory. Never stored in the session cache."""

    sandbox: OpenSandboxProxy
    backend: BackendProtocol
    task: TaskContext
    details: dict[str, Any] | None = field(default=None, compare=False, repr=False)
    base_version: BaseVersion | None = None

    async def check_base(self, url: str) -> None:
        if self.base_version is None:
            raise ValueError("缺少基础工作区版本。")
        await self.base_version.check(self.sandbox, self.task.repo_dir, url)

    def task_payload(self) -> dict[str, Any] | None:
        """Merge presentation facts with the authoritative task identity."""
        if self.task.task_id is None:
            return None
        identity = self.task.checkpoint()
        identity.pop("operation")
        if identity["pr_number"] is None:
            identity.pop("pr_number")
        return {**(self.details or {}), **identity}

    def with_task(self, task: TaskContext, payload: dict | None) -> Workspace:
        details = {k: v for k, v in (payload or {}).items() if k not in task.checkpoint()}
        return replace(self, task=task, details=details)


def workspace_task(runtime: SandboxRuntime | Workspace) -> TaskContext | None:
    return runtime.task if isinstance(runtime, Workspace) else None


def workspace_directory(settings: Settings, session: Session, runtime: SandboxRuntime | Workspace) -> str:
    task = workspace_task(runtime)
    return task.repo_dir if task is not None else default_repo_dir(settings, session)


class WorkspaceManager:
    """Prepare and verify directories. SessionManager owns the sandbox lifetime."""

    def __init__(self, *, settings: Settings, database: Database, store: BaseStore, safety: CommandSafety):
        self._settings = settings
        self._db = database
        self._store = store
        self._safety = safety
        self._root = PurePosixPath(settings.sandbox_project_dir)

    def task_root(self, task_id: int) -> str:
        return (self._root / "tasks" / str(task_id)).as_posix()

    def _workspace(self, runtime: SandboxRuntime, task: TaskContext) -> Workspace:
        backend = build_composite_backend(
            OpenSandboxBackend(runtime.sandbox, safety=self._safety, cwd=task.repo_dir),
            self._store,
        )
        return Workspace(runtime.sandbox, backend, task)

    async def _plan_checkout(
        self, session: Session, plan_id: int, *, expected_binding: int | None,
        delivery_only: bool, resume_approval: bool,
    ) -> tuple[RepositoryBinding, PlanCheckout | None]:
        async with self._db.session() as db:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if plan is None:
                raise ValueError("未找到当前会话的方案，无法绑定工作区。")
            stages = await list_repository_stages(db, session_id=session.db_id, plan_id=plan_id)
            if delivery_only:
                if plan.status not in {"pending", "executing", "done", "failed"}:
                    raise ValueError("该方案尚未确认，不能交付。")
                candidates = [
                    stage.binding for stage in stages
                    if (expected_binding is None or stage.binding.id == expected_binding)
                    and (expected_binding is not None or not stage.delivered)
                    and await db.get(PlanCheckout, (plan_id, stage.binding.id)) is not None
                ]
                if len(candidates) != 1:
                    raise ValueError("无法确定要交付的方案仓库，请明确指定仓库。")
                expected_binding = candidates[0].id
            if expected_binding is not None:
                # Explicit task repositories may be prepared concurrently. The step
                # scheduler checks dependencies independently of physical checkout.
                binding = next((stage.binding for stage in stages if stage.binding.id == expected_binding), None)
            elif stages:
                stage = next_repository_stage(stages)
                if stage is None:
                    raise ValueError("方案涉及的仓库均已验收并登记 PR，请查看交付汇总。")
                binding = stage.binding
            else:
                binding = None
            if binding is None:
                raise ValueError("方案目标仓库不存在或已变化，拒绝使用其他工作区。")
            return binding, await db.get(PlanCheckout, (plan_id, binding.id))

    async def prepare_plan(
        self, session: Session, runtime: SandboxRuntime, plan_id: int,
        *, expected_binding: int | None = None, delivery_only: bool = False,
        resume_approval: bool = False,
    ) -> tuple[Session, Workspace]:
        """Resolve the plan stage and verify its pinned Git worktree."""
        binding, pinned = await self._plan_checkout(
            session, plan_id, expected_binding=expected_binding,
            delivery_only=delivery_only, resume_approval=resume_approval,
        )
        async with self._db.session() as db:
            task = await dao.get_task_by_plan(db, session=session, plan_id=plan_id)
            if task is None:
                raise ValueError("该方案没有已打开的任务，请先调用 openWorkTask。")
            row = await dao.get_task_repository(db, session=session, task_id=task.id, session_repo_id=binding.id)
            if row is None or row.task.status not in dao.ACTIVE_TASK_STATUSES:
                raise ValueError("该方案没有匹配的活跃任务仓库。")
        return await self.prepare_checkout(session, runtime, row, pinned=pinned,
                                           existing=delivery_only or resume_approval)

    async def _requires_original_repository(self, binding_id: int, *, db=None) -> bool:
        """A fresh clone cannot restore the common Git directory of linked worktrees."""
        row = WorkTaskRepository
        query = select(row.task_id).outerjoin(PullRequest, PullRequest.id == row.pull_request_id).where(
            row.session_repo_id == binding_id, row.prepared.is_(True),
            PullRequest.source.is_distinct_from(dao.PR_SOURCE_EXTERNAL),
        ).limit(1)
        if db is not None:
            return await db.scalar(query) is not None
        async with self._db.session() as reader:
            return await reader.scalar(query) is not None

    def configured_branch(self, scoped: Session) -> str:
        settings = self._settings
        if scoped.runtime_settings is not None:
            if scoped.runtime_settings.user_id != (scoped.user_id or 0):
                raise ValueError("仓库基准配置与当前用户不一致。")
            settings = settings_for_user(settings, scoped.runtime_settings)
        return settings.default_branch_for(scoped.repo.platform).strip()

    async def resolve_repository_base(
        self, scoped: Session, runtime: SandboxRuntime, *,
        first_checkout: PlanWorktree | None = None, require_existing: bool | None = None,
    ) -> tuple[str, str]:
        """Fetch a verified base for a new task or memory snapshot without changing HEAD."""
        binding, repo = scoped.target_binding, scoped.repo
        if binding is None or repo is None:
            raise ValueError("请先确定目标仓库。")
        configured = self.configured_branch(scoped)
        if require_existing is None:
            require_existing = await self._requires_original_repository(binding.id)
        preflight = first_checkout.unclaimed_command() if first_checkout else ""
        result = await runtime.sandbox.run(
            preflight + repository_checkout_command(
                self._root / binding.checkout_subdir, repo.web_url, primary_branch=configured,
                require_existing=require_existing,
            ),
            timeout=timedelta(seconds=180),
        )
        if result.exit_code != 0:
            raise ValueError("无法更新仓库基准分支，请检查目标分支配置及仓库权限。")
        return repository_base(result.stdout or "", configured)

    async def _verify_tree(self, scoped, runtime, worktree, base_commit, *, required):
        guard = TaskGit(str(worktree.checkout), worktree.task_id, worktree.repository_id, worktree.branch,
                        scoped.repo.web_url, base_commit, False)
        if required:
            await guard.check(runtime.sandbox)
            return
        command = worktree.ensure_command(base_commit) + guard.command()
        checked = await runtime.sandbox.run(
            "set -eu\n"
            f"[ \"$(git -C {shlex.quote(worktree.repository.as_posix())} remote get-url origin)\""
            f" = {shlex.quote(scoped.repo.web_url)} ]\n" + command,
            timeout=timedelta(seconds=120),
        )
        if checked.exit_code != 0:
            raise ValueError("无法从已登记基线创建或续接工作树，已保留现场。")

    async def _prepare_linked(self, scoped, runtime, original, worktree):
        binding = scoped.target_binding
        plan_id = original.task.plan_id

        def registration(row, pin):
            baseline = (pin.base_ref, pin.base_commit) if pin else None
            return row.branch, row.base_ref, row.base_commit, row.prepared, baseline

        async def reload_locked(db):
            current = await dao.get_task_repository(
                db, session=scoped, task_id=worktree.task_id, session_repo_id=binding.id, lock=True,
            )
            if (not current or current.task.status not in dao.ACTIVE_TASK_STATUSES
                    or current.task.plan_id != plan_id or current.pull_request_id != original.pull_request_id
                    or current.identity.id != worktree.repository_id
                    or not await has_repository_access(db, scoped, binding, lock=True)):
                raise ValueError("准备期间任务或仓库身份已变化。")
            check_workspace_version(current, binding.repository_id)
            pin = await db.get(PlanCheckout, (plan_id, binding.id), populate_existing=True) if plan_id else None
            if pin and (current.base_ref not in ("", pin.base_ref) or current.base_commit not in ("", pin.base_commit)):
                raise ValueError("任务与方案的初始基线不一致。")
            return current, pin

        async with self._db.checkout_session(worktree.task_id, binding.id) as db:
            # Another worker may have finished while we waited. Do not use the caller's stale row.
            async with db.begin():
                current, pin = await reload_locked(db)
                expected = registration(current, pin)
                required = current.prepared or pin is not None
                base_ref, base_commit = (pin.base_ref, pin.base_commit) if pin else (current.base_ref, current.base_commit)
                if base_commit and (not base_ref or current.branch != worktree.branch):
                    raise ValueError("任务基线登记不完整，拒绝自动接管。")
                if not base_commit:
                    require_repo = await self._requires_original_repository(binding.id, db=db)

            if not base_commit:
                base_ref, base_commit = await self.resolve_repository_base(
                    scoped, runtime, first_checkout=worktree, require_existing=require_repo,
                )
                async with db.begin():
                    current, pin = await reload_locked(db)
                    if registration(current, pin) != expected or current.base_ref not in ("", base_ref):
                        raise ValueError("登记前任务基准已变化，请重新核验。")
                    current.branch = worktree.branch
                    current.base_ref, current.base_commit = base_ref, base_commit
                    expected = registration(current, pin)

            await self._verify_tree(scoped, runtime, worktree, base_commit, required=required)
            async with db.begin():
                current, saved = await reload_locked(db)
                if registration(current, saved) != expected:
                    raise ValueError("准备期间任务或工作区基准已变化。")
                current.base_ref, current.base_commit, current.prepared = base_ref, base_commit, True
                if plan_id and not saved:
                    db.add(PlanCheckout(plan_id=plan_id, session_repo_id=binding.id,
                                        base_ref=base_ref, base_commit=base_commit))
            return base_ref

    async def prepare_checkout(self, session, runtime, row, *, pinned=None, existing=False):
        binding = session.get_repository(row.session_repo_id)
        scoped = session.for_repository(binding.id)
        plan_id = row.task.plan_id
        check_workspace_version(row, binding.repository_id)
        worktree = PlanWorktree(self._root, row.task_id, binding.repository_id)
        if existing and not row.prepared:
            raise ValueError("原任务工作区尚未准备，不能恢复或交付。")
        if row.prepared:
            if pinned and (row.base_ref, row.base_commit) != (pinned.base_ref, pinned.base_commit):
                raise ValueError("任务与方案的初始基线不一致。")
            base_ref = row.base_ref
            await self._verify_tree(scoped, runtime, worktree, row.base_commit, required=True)
        else:
            base_ref = await self._prepare_linked(scoped, runtime, row, worktree)
        task = TaskContext(
            session.db_id, binding.id, worktree.checkout.as_posix(),
            task_id=row.task_id, plan_id=plan_id, branch=worktree.branch, base_ref=base_ref,
        )
        return scoped, self._workspace(runtime, task)

    async def prepare_repository(
        self, session: Session, runtime: SandboxRuntime, *, binding_id: int, notify: Notice | None = None,
    ) -> tuple[Session, Workspace]:
        binding = session.get_repository(binding_id)
        scoped = session.for_repository(binding.id)
        directory = self._root / binding.checkout_subdir
        configured = self.configured_branch(scoped)

        async def send_notice(message: str) -> bool:
            if not notify or not await notify(message):
                return False
            await require_repository_access(self._db, session, binding)
            if session.get_repository(binding.id) != binding or self.configured_branch(session.for_repository(binding.id)) != configured:
                raise ValueError("告知期间仓库或目标分支配置已变化，已停止准备基础工作区。")
            return True

        version = await sync_base(
            runtime.sandbox, directory, scoped.repo.web_url, configured,
            require_existing=await self._requires_original_repository(binding.id), notify=send_notice,
        )
        task = TaskContext(session.db_id, binding.id, directory.as_posix(), operation="verify")
        return scoped, replace(self._workspace(runtime, task), base_version=version)

    def pull_tracker(self, session: Session):
        from ai_coding_harness.server.pull_tracking import PullTracker
        from ai_coding_harness.tools.git import build_git_client

        settings = self._settings
        if session.runtime_settings is not None:
            settings = settings_for_user(settings, session.runtime_settings)
        return PullTracker(settings, self._db, session.repo, session.db_id, build_git_client(settings, session.repo))

    async def prepare_pull(
        self, session: Session, runtime: SandboxRuntime, *, number: int, binding_id: int | None, task_id: int,
        require_existing: bool, expected_branch: str, base_commit: str,
    ) -> tuple[Session, Workspace]:
        from ai_coding_harness.server.pr_workspace import pull_head, pull_refs, sync_pull_workspace
        from ai_coding_harness.tools.pr_client import PrLookupError

        binding = session.get_repository(binding_id)
        scoped = session.for_repository(binding.id)
        repo = scoped.repo
        tracker = self.pull_tracker(scoped)
        try:
            raw, pull = await tracker.lookup(number)
        except PrLookupError as exc:
            raise ValueError(str(exc)) from exc
        refs = pull_refs(raw)
        head = raw.get("head") or {}
        head_repo = head.get("repo") or {} if isinstance(head, dict) else {}
        head_full_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
        if isinstance(head_full_name, str) and head_full_name.casefold() != repo.full_name.casefold():
            raise ValueError(f"PR #{number} 来自其他仓库，不能用当前仓库凭据直接续接。")
        if pull.state != "open" or not refs or refs["base"] == refs["head"] or not pull_head(raw)[1]:
            raise ValueError(f"PR #{number} 不可续接，或缺少可信的分支和提交信息。")
        if refs["head"] != expected_branch:
            raise ValueError("PR 来源分支与登记的任务分支不一致，已保留原工作区。")
        directory = (self._root / "tasks" / str(task_id) / str(binding.repository_id)).as_posix()
        if require_existing:
            guard = TaskGit(directory, task_id, binding.repository_id, expected_branch, repo.web_url, base_commit, True)
            await guard.check(runtime.sandbox, {"fetch"})
        sync = await sync_pull_workspace(
            runtime, repo_url=repo.web_url, repo_dir=directory, pull=raw, verify_origin=True,
            require_existing=require_existing,
        )
        if not sync.ok:
            raise ValueError(sync.message)
        task = TaskContext(
            session.db_id, binding.id, directory, branch=refs["head"],
            base_ref=refs["base"], pull_request_id=pull.id,
        )
        return scoped, self._workspace(runtime, task)
