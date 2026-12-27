"""Pin one Coder delegation to the verified workspace for its live execution."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, replace

from ai_coding_harness.agent.turn_context import TurnContext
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
                raise ValueError("任务、关联 PR 或分支已变化，请重新核对工作区。")
            if row.pull_request_id is not None and (not row.pull or row.pull.state != "open"):
                raise ValueError("关联 PR 已结束或无法核验，请重新核对工作区。")
            if task.plan_id is None or task.plan_read_only:
                return
            plan = await dao.get_plan(db, session_id=task.session_id, plan_id=task.plan_id)
            if plan is None or plan.format_version not in (1, STRUCTURED_FORMAT):
                raise ValueError("方案不存在或版本不受支持。")
            if plan.status != "executing" and not (plan.format_version == 1 and plan.status == "pending"):
                raise ValueError("方案不在可实施状态，请重新确认原目标。")
            stages = await list_repository_stages(db, session_id=task.session_id, plan_id=task.plan_id)
            stage = next_repository_stage(stages)
            if stages and (stage is None or stage.binding.id != task.session_repo_id):
                raise ValueError("方案仓库阶段已变化，请重新核对交付进度。")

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
            or turn.binding_failed or turn.target_scope.failure
        ):
            raise ValueError("会话、仓库或沙箱与当前任务不一致，请重新核对工作区。")
        scope = turn.target_scope
        if any(getattr(scope, key) not in (None, getattr(task, key)) for key in (
            "task_id", "session_repo_id", "plan_id", "pr_number", "review_id", "operation",
        )):
            raise ValueError("本轮选择与已绑定任务不一致。")
        plan = turn.plan
        authority = None if task.plan_read_only else task.plan_id
        if (plan.awaiting_confirmation_id is not None or plan.confirmed_plan_id != authority
                or (task.plan_id is not None and plan.plan_id != task.plan_id)):
            raise ValueError("方案或实施权限已变化，请核对原任务。")
        if task.operation == "repair":
            if not (task.review_id and task.submission_id and task.reviewed_sha):
                raise ValueError("缺少原任务的审查或提交快照。")
            # A successful submission may advance local progress, never the reviewed candidate.
            task = replace(task, progress_sha=None)
        elif task.operation not in {"execute", "resume", "deliver"}:
            raise ValueError("当前操作未授权委派实施。")
        return cls(session.user_id, task, sandbox.id, sandbox.generation, runtime.credential_version)


active_coder_target: ContextVar[CoderTarget | None] = ContextVar("active_coder_target", default=None)


def coder_target_changed(turn: TurnContext | None) -> bool:
    target = active_coder_target.get()
    if target is None:
        return False
    try:
        return turn is None or target != CoderTarget.capture(turn)
    except ValueError:
        return True
