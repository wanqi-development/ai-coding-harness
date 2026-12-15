"""Bind model-supplied identifiers to the current turn's execution resources."""

from dataclasses import replace

from pydantic import BaseModel, Field, model_validator

from ai_coding_harness.db import dao
from ai_coding_harness.db.models import PullRequest
from ai_coding_harness.session.task_context import TaskOperation
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.work_task import TASK_RELATION, WorkTaskContext, open_repository_task


class WorkTarget(BaseModel):
    task_id: int | None = Field(default=None, gt=0)
    plan_id: int | None = Field(default=None, gt=0)
    pr_number: int | None = Field(default=None, gt=0)
    session_repo_id: int | None = Field(default=None, gt=0)
    operation: TaskOperation = "verify"
    requirement: str
    relation: TASK_RELATION | None = None
    title: str = ''
    base_ref: str = ''

    @model_validator(mode="after")
    def validate_target(self):
        if self.task_id is not None and (self.plan_id is not None or self.pr_number is not None):
            raise ValueError("指定任务 ID 时请省略方案和 PR。")
        if self.plan_id is not None and self.pr_number is not None:
            raise ValueError("请选择一个方案或 PR。")
        if self.task_id is None and self.plan_id is None and self.pr_number is None and self.session_repo_id is None:
            raise ValueError("请选择一个方案、PR 或会话仓库。")
        return self


async def _resolve_task(database, session, target, *, restoring):
    if target.task_id is None:
        return target, None
    async with database.session() as db:
        task = await dao.get_task_by_id(
            db, session=session, task_id=target.task_id, session_repo_id=target.session_repo_id,
        )
        if task is None or task.status not in dao.ACTIVE_TASK_STATUSES:
            raise ValueError(f"当前工作区没有匹配的活跃任务 #{target.task_id}。")
        number = None
        if task.pull_request_id is not None and task.plan_id is None:
            pull = await db.get(PullRequest, task.pull_request_id)
            if pull is None or pull.state != "open" or (
                pull.platform, pull.repo_owner.lower(), pull.repo_name.lower()
            ) != (task.git_platform, task.owner.lower(), task.repo.lower()):
                raise ValueError("无法核对任务关联的 PR。")
            number = pull.number
        if restoring and target.pr_number is None:
            # A PR linked during delivery does not move the original checkout.
            number = None
        if restoring and (target.plan_id, target.pr_number) != (task.plan_id, number):
            raise ValueError("审批对应的任务目标已变化。")
        return target.model_copy(update={
            "session_repo_id": task.session_repo_id, "plan_id": task.plan_id, "pr_number": number,
        }), task.pull_request_id


async def _prepare(manager, records, session, runtime, target, *, restoring):
    binding_id = target.session_repo_id
    if target.plan_id is not None:
        if restoring:
            return await manager.workspaces.prepare_plan(
                session, runtime, target.plan_id, expected_binding=binding_id, resume_approval=True,
            )
        delivery = target.operation in {"verify", "deliver"}
        if not delivery:
            await records.confirm_plan_target(session, target.plan_id, resume=target.operation == "resume")
        return await manager.workspaces.prepare_plan(
            session, runtime, target.plan_id, expected_binding=binding_id, delivery_only=delivery,
        )
    if target.pr_number is not None:
        return await manager.workspaces.prepare_pull(
            session, runtime, number=target.pr_number, binding_id=binding_id,
        )
    return await manager.workspaces.prepare_repository(session, runtime, binding_id=binding_id)


async def _task_payload(database, session, workspace, target, selected_pull_id, *, restoring, saved):
    plan_id, pr_number = target.plan_id, target.pr_number
    existing_plan_workspace = target.operation in {'verify', 'deliver'} or restoring
    prepared = workspace.task
    binding_id = prepared.session_repo_id
    async with database.session() as db:
        task = None
        if target.task_id is not None:
            task = await dao.get_task_by_id(db, session=session, task_id=target.task_id, session_repo_id=binding_id)
            if (task is None or task.status not in dao.ACTIVE_TASK_STATUSES or task.plan_id != plan_id
                    or task.pull_request_id != selected_pull_id):
                raise ValueError("任务已变化，请重新选择工作目标。")
            if saved and any((saved[k] or None) != (getattr(task, k) or None) for k in (
                "branch", "base_ref", "pull_request_id", "session_repo_id", "plan_id",
            ) if k in saved):
                raise ValueError('审批对应的任务已变化。')
        elif plan_id is not None:
            task = await dao.get_task_by_plan(db, session=session, session_repo_id=binding_id, plan_id=plan_id)
            if task is None and not existing_plan_workspace:
                task = await dao.create_work_task(
                    db, session=session, session_repo_id=binding_id, plan_id=plan_id,
                    title=f"方案 #{plan_id}", requirement_summary=target.requirement,
                    branch=prepared.branch, base_ref=prepared.base_ref,
                )
        elif prepared.pull_request_id is not None:
            task = await dao.get_task_by_pr(
                db, session=session, session_repo_id=binding_id, pull_request_id=prepared.pull_request_id,
            )
            if task is None and not restoring:
                pull = await db.get(PullRequest, prepared.pull_request_id)
                if pull is None or pull.state != "open":
                    raise ValueError("目标 PR 不存在或已关闭。")
                task = await dao.create_work_task(
                    db, session=session, session_repo_id=binding_id, title=pull.title or f"PR #{pr_number}",
                    requirement_summary=target.requirement, branch=prepared.branch, base_ref=prepared.base_ref,
                    pull_request_id=pull.id, status="pr_open",
                )
        if plan_id is not None or pr_number is not None:
            if task is None or (pr_number is not None and task.pull_request_id != prepared.pull_request_id):
                raise ValueError("找不到与目标工作区匹配的任务。")
            if (task.branch, task.base_ref) != (prepared.branch, prepared.base_ref):
                raise ValueError("任务分支与目标工作区不匹配。")
        payload = dao.work_task_payload(task, await dao.submissions_for(db, task.id)) if task is not None else None

    return payload


def _apply_workspace(state, workspace, target, payload, *, restoring):
    prepared = workspace.task
    plan_id, pr_number = target.plan_id, target.pr_number
    state.task_context = replace(
        prepared,
        pr_number=pr_number,
        task_id=payload["task_id"] if payload else None, plan_id=plan_id,
        pull_request_id=payload["pull_request_id"] if payload else None,
        branch=prepared.branch or (payload["branch"] if payload else None) or None,
        base_ref=prepared.base_ref or (payload["base_ref"] if payload else None) or None,
        operation=target.operation if plan_id is not None or pr_number is not None else None,
    )
    if plan_id is not None and not restoring:
        state.plan_id = plan_id
        if not state.task_context.delivery_only:
            state.confirmed_plan_id = plan_id
    state.work_task_payload = payload
    state.validation_backend = workspace.backend
    state.validation_repo_dir = prepared.repo_dir
    if prepared.pull_request_id is not None:
        state.pr_refs = {"head": prepared.branch, "base": prepared.base_ref}
    return replace(workspace, task=state.task_context)


async def bind_work_target(manager, database, records, session, runtime, state, target: WorkTarget, *, saved=None):
    """Prepare, validate and publish the workspace together before assembling its tools."""
    if session.user_id is None:
        raise ValueError("工作目标缺少所属用户，不能绑定任务。")
    restoring = saved is not None
    target, pull_id = await _resolve_task(database, session, target, restoring=restoring)
    if isinstance(runtime, Workspace):
        if (target.task_id not in (None, runtime.task.task_id) and runtime.task.task_id is not None
                or target.plan_id != state.execution_plan_id or target.pr_number != state.execution_pr_number
                or target.session_repo_id not in (None, runtime.task.session_repo_id)):
            raise ValueError("本轮已绑定其他工作区，请沿用当前目标。")
        if runtime.task.task_id is not None or (target.task_id is None and target.relation is None):
            return session, runtime
        scoped, workspace = session, runtime
    else:
        scoped, workspace = await _prepare(manager, records, session, runtime, target, restoring=restoring)
    if target.session_repo_id not in (None, workspace.task.session_repo_id):
        raise ValueError("目标仓库与工作区不一致。")
    if target.task_id is None and target.plan_id is None and target.pr_number is None:
        payload = None
        if target.relation is not None and not restoring:
            ctx = WorkTaskContext(
                database, scoped, pulls=manager.workspaces.pull_tracker(scoped),
                workspace_task=workspace.task, bind_worktree=True,
            )
            payload = await open_repository_task(
                ctx, None, relation=target.relation, requirement=target.requirement,
                title=target.title, base_ref=target.base_ref,
            )
            if isinstance(payload, str):
                raise ValueError(payload)
    else:
        payload = await _task_payload(
            database, session, workspace, target, pull_id, restoring=restoring,
            saved=saved,
        )
    return scoped, _apply_workspace(state, workspace, target, payload, restoring=restoring)
