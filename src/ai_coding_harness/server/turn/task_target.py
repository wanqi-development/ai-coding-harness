"""Bind model-supplied identifiers to the current turn's execution resources."""

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from ai_coding_harness.db import dao
from ai_coding_harness.db.models import PullRequest


class WorkTarget(BaseModel):
    task_id: int | None = Field(default=None, gt=0)
    plan_id: int | None = Field(default=None, gt=0)
    pr_number: int | None = Field(default=None, gt=0)
    session_repo_id: int | None = Field(default=None, gt=0)
    operation: Literal["execute", "resume", "verify", "deliver"] = "verify"
    requirement: str

    @model_validator(mode="after")
    def validate_target(self):
        if self.task_id is not None and (self.plan_id is not None or self.pr_number is not None):
            raise ValueError("指定任务 ID 时请省略方案和 PR。")
        if self.plan_id is not None and self.pr_number is not None:
            raise ValueError("请选择一个方案或 PR。")
        if self.plan_id is None and self.pr_number is None and self.session_repo_id is None:
            raise ValueError("请选择一个方案、PR 或会话仓库。")
        return self


async def bind_work_target(manager, database, records, session, runtime, state, target: WorkTarget):
    """Prepare a worktree before rebuilding its dependent tools."""
    if session.user_id is None:
        raise ValueError("工作目标缺少所属用户，不能绑定任务。")
    if runtime.repo_dir is not None:
        if (
            target.plan_id != state.execution_plan_id
            or target.pr_number != state.execution_pr_number
            or target.session_repo_id not in (None, runtime.session_repo_id)
        ):
            raise ValueError("本轮已绑定其他工作区，请沿用当前目标。")
        return session, runtime

    plan_id = target.plan_id
    existing_plan_workspace = plan_id is not None and target.operation in {"verify", "deliver"}
    if plan_id is None and target.pr_number is None:
        scoped, prepared = await manager.prepare_repository_execution(
            session, runtime, binding_id=target.session_repo_id,
        )
    elif plan_id is None:
        scoped, prepared = await manager.prepare_pull_execution(
            session, runtime, number=target.pr_number, binding_id=target.session_repo_id,
            requirement=target.requirement,
        )
    else:
        if not existing_plan_workspace:
            await records.confirm_plan_target(session, plan_id, resume=target.operation == "resume")
        scoped, prepared = await manager.prepare_plan_execution(
            session, runtime, plan_id, expected_binding=target.session_repo_id,
            delivery_only=existing_plan_workspace,
        )

    scope = dao.WorkTaskScope(
        session.user_id, scoped.repo.platform.value, scoped.repo.owner, scoped.repo.repo,
        plan_id=prepared.plan_id, session_id=session.db_id, pull_request_id=prepared.pull_request_id,
    )
    async with database.session() as db:
        candidates = (
            await dao.active_work_tasks(db, scope=scope)
            if any(value is not None for value in (plan_id, target.pr_number, target.task_id)) else []
        )
        if target.task_id is not None:
            candidates = [task for task in candidates if task.id == target.task_id]
            if not candidates:
                raise ValueError(f"当前工作区没有匹配的活跃任务 #{target.task_id}。")
            if candidates[0].pull_request_id is not None:
                pull = await db.get(PullRequest, candidates[0].pull_request_id)
                label = f"PR #{pull.number}" if pull is not None else "任务关联的 PR"
                raise ValueError(f"任务 #{target.task_id} 已关联 {label}，请通过 pr_number 绑定 PR 工作区。")
        if len(candidates) > 1:
            ids = "、".join(f"#{task.id}" for task in candidates)
            raise ValueError(f"目标匹配多个活跃任务（{ids}），请先核对任务和工作区。")
        task = (candidates[0], await dao.submissions_for(db, candidates[0].id)) if candidates else None
        if task is None and plan_id is not None and not existing_plan_workspace:
            created = await dao.create_work_task(
                db, scope=scope, title=f"方案 #{plan_id}", requirement_summary=target.requirement,
                branch=prepared.branch, base_ref=prepared.base_ref,
            )
            task = (created, [])
        if plan_id is not None or target.pr_number is not None:
            if task is None:
                raise ValueError("找不到与目标工作区匹配的任务。")
            if (task[0].branch, task[0].base_ref) != (prepared.branch, prepared.base_ref):
                raise ValueError("任务分支与目标工作区不匹配。")
        payload = dao.work_task_payload(*task) if task is not None else None

    state.execution_plan_id = plan_id
    state.execution_pr_number = target.pr_number
    state.execution_session_repo_id = prepared.session_repo_id
    state.delivery_only = existing_plan_workspace
    if plan_id is not None:
        state.plan_id = plan_id
        if not existing_plan_workspace:
            state.confirmed_plan_id = plan_id
    state.work_task_id = payload["task_id"] if payload else None
    state.work_task_payload = payload
    state.validation_backend = prepared.backend
    state.validation_repo_dir = prepared.repo_dir
    if prepared.pull_request_id is not None:
        state.pr_refs = {"head": prepared.branch, "base": prepared.base_ref}
    return scoped, prepared
