"""Pin one Coder delegation to the verified workspace for its live execution."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field, replace

from ai_coding_harness.agent.turn_context import ResourceKey, TurnContext
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao.structured_plans import STRUCTURED_FORMAT
from ai_coding_harness.server.plan_delivery import list_repository_stages, next_repository_stage
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.task_context import TaskContext


@dataclass(frozen=True, slots=True)
class CoderTarget:
    user_id: int
    task: TaskContext
    sandbox_id: str
    generation: int
    credential_version: int

    async def verify(self, database: Database, session: Session) -> None:
        """Read the current task and delivery order without claiming steps or restarting a plan."""
        task = self.task
        async with database.session() as db:
            row = await dao.get_task_repository(
                db, session=session, task_id=task.task_id, session_repo_id=task.session_repo_id,
            )
            if (row is None or row.task.status not in dao.ACTIVE_TASK_STATUSES or row.task.user_id != self.user_id
                    or (row.task.plan_id, row.pull_request_id) != (task.plan_id, task.pull_request_id)
                    or (row.branch or None, row.base_ref or None) != (task.branch, task.base_ref)):
                raise ValueError("任务、关联 PR 或分支已变化。")
            if row.pull_request_id is not None and (not row.pull or row.pull.state != "open"):
                raise ValueError("关联 PR 已结束或无法核验。")
            if task.plan_id is None or task.plan_read_only:
                return
            plan = await dao.get_plan(db, session_id=task.session_id, plan_id=task.plan_id)
            if plan is None or plan.format_version not in (1, STRUCTURED_FORMAT):
                raise ValueError("方案不存在或版本不受支持。")
            if plan.status != "executing" and not (plan.format_version == STRUCTURED_FORMAT
                                                   and plan.status in {"pending", "failed"}):
                raise ValueError("方案不在可实施状态。")
            stages = await list_repository_stages(db, session_id=task.session_id, plan_id=task.plan_id)
            stage = next_repository_stage(stages)
            if stages and (stage is None or stage.binding.id != task.session_repo_id):
                raise ValueError("方案仓库阶段已变化。")

    @classmethod
    def capture(cls, turn: TurnContext) -> CoderTarget:
        session, task = turn.session, turn.task
        base, runtime = turn.base_workspace
        binding = getattr(session, "target_binding", None)
        sandbox = turn.runtime.sandbox
        if (
            not binding or not task or not task.task_id or not task.repo_dir or not session.user_id
            or (base.db_id, base.user_id) != (session.db_id, session.user_id)
            or task.session_id != session.db_id or binding.id != task.session_repo_id
            or not sandbox or sandbox is not runtime.sandbox or not getattr(sandbox, "id", None)
            or getattr(sandbox, "generation", None) is None or getattr(runtime, "credential_version", None) is None
            or turn.task_closed or turn.task_id != task.task_id
        ):
            raise ValueError("会话、仓库或沙箱与当前任务不一致。")
        plan = turn.plan
        authority = None if task.plan_read_only else task.plan_id
        if (plan.awaiting_confirmation_id is not None or plan.confirmed_plan_id != authority
                or (task.plan_id is not None and plan.plan_id != task.plan_id)):
            raise ValueError("方案或实施权限已变化。")
        # Report metadata describes evidence, not the identity of a delegation.
        task = replace(task, review_id=None, submission_id=None, reviewed_sha=None, progress_sha=None)
        return cls(session.user_id, task, sandbox.id, sandbox.generation, runtime.credential_version)


@dataclass(frozen=True, slots=True)
class TaskGrant:
    """Pin identity, sandbox and the authorized repository set, never a selected checkout."""

    session_id: int
    user_id: int
    task_id: int
    repositories: frozenset[tuple[int, int]]
    sandbox_id: str
    generation: int
    credential_version: int
    confirmed_plan_id: int | None = field(default=None, compare=False)
    source_checks: dict[ResourceKey, int] = field(default_factory=dict, compare=False, repr=False)

    @classmethod
    def capture(cls, turn: TurnContext) -> TaskGrant:
        session, runtime = turn.base_workspace
        sandbox = runtime.sandbox
        if (not session.user_id or not turn.task_id or turn.task_closed
                or turn.opened_task.get("task_id") != turn.task_id or not sandbox
                or not getattr(sandbox, "id", None) or getattr(sandbox, "generation", None) is None):
            raise ValueError("任务或沙箱身份不可用。")
        rows = turn.opened_task["repositories"]
        keys = frozenset((row["session_repo_id"], row["repository_id"]) for row in rows)
        if not keys or any(session.get_repository(k).repository_id != rid for k, rid in keys):
            raise ValueError("任务仓库绑定已变化。")
        return cls(session.db_id, session.user_id, turn.task_id, keys, sandbox.id,
                   sandbox.generation, runtime.credential_version, turn.plan.confirmed_plan_id)

    async def verify(self, database, session):
        async with database.session() as db:
            task = await dao.get_task_by_id(db, session=session, task_id=self.task_id)
            if (not task or task.status not in dao.ACTIVE_TASK_STATUSES or task.user_id != self.user_id
                    or self.repositories != {(r.session_repo_id, r.identity.id) for r in task.repositories}):
                raise ValueError("任务或仓库范围已变化。")
            if task.plan_id:
                status = await dao.plan_status(db, session_id=self.session_id, plan_id=task.plan_id)
                if self.confirmed_plan_id == task.plan_id and status in {"pending", "failed"}:
                    return
                if status != "executing" and (status not in {"pending", "done", "failed"}
                                              or not any(row.prepared for row in task.repositories)):
                    raise ValueError("方案不在可实施状态，且没有可交付的工作区。")


active_coder_target: ContextVar[CoderTarget | TaskGrant | None] = ContextVar("active_coder_target", default=None)


def coder_sources(turn: TurnContext) -> dict[ResourceKey, int]:
    """Sibling tools share the grant. A resumed graph may have no live grant."""
    grant = active_coder_target.get()
    return grant.source_checks if isinstance(grant, TaskGrant) else turn.coder_sources


def coder_target_changed(turn: TurnContext | None) -> bool:
    target = active_coder_target.get()
    if target is None:
        return False
    try:
        return turn is None or target != type(target).capture(turn)
    except ValueError:
        return True
