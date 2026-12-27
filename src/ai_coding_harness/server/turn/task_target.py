"""Prepare a repository checkout for an already opened task."""

from dataclasses import replace

from pydantic import BaseModel, ConfigDict, Field

from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.pull_requests import PR_SOURCE_EXTERNAL, PR_SOURCE_UNKNOWN
from ai_coding_harness.server.pull_tracking import refresh_task_pulls
from ai_coding_harness.session.task_context import TaskOperation


class WorkTarget(BaseModel):
    """Internal repository dispatch. No user-visible task creation fields."""

    model_config = ConfigDict(extra="forbid")
    task_id: int | None = Field(default=None, gt=0)
    session_repo_id: int | None = Field(default=None, gt=0)
    plan_id: int | None = Field(default=None, gt=0)
    pr_number: int | None = Field(default=None, gt=0)
    review_id: int | None = Field(default=None, gt=0)
    operation: TaskOperation = "verify"


async def repositories(db, session, task_id):
    task = await dao.get_task_by_id(db, session=session, task_id=task_id)
    return task.repositories if task else []


async def bind_work_target(manager, database, records, session, runtime, target: WorkTarget, *, saved=None, scope=None):
    key = target.session_repo_id
    if not target.task_id:
        if target.operation != "verify" or not key or target.plan_id or target.pr_number:
            raise ValueError("仅允许只读访问基础仓库。")
        return await manager.workspaces.prepare_repository(session, runtime, binding_id=key)
    await refresh_task_pulls(database, session, task_id=target.task_id,
                             factory=lambda scoped: manager.workspaces.pull_tracker(scoped))
    async with database.session() as db:
        rows = await repositories(db, session, target.task_id)
        if key is None and len(rows) == 1:
            key = rows[0].session_repo_id
        row = next((item for item in rows if item.session_repo_id == key), None)
        if row is None or row.task.status not in dao.ACTIVE_TASK_STATUSES:
            raise ValueError("请指定属于当前任务的唯一 session_repo_id。")
        plan_id = row.task.plan_id
        if target.operation == "deliver" and not row.prepared:
            raise ValueError("Git 操作只能复用已准备的任务工作区。")
        if row.pull and row.pull.state in {"closed", "merged"} and target.operation != "verify":
            raise ValueError("该仓库的 PR 已结束。")
        number = None
        if row.pull_request_id is not None:
            if not row.pull or row.pull.source == PR_SOURCE_UNKNOWN:
                raise ValueError("无法核验关联 PR 的来源。")
            if row.pull.source == PR_SOURCE_EXTERNAL:
                if row.pull.state != "open":
                    raise ValueError("原 PR 不可用。")
                number = row.pull.number
        if saved and any(saved.get(k) != v for k, v in {
            "session_repo_id": key, "plan_id": plan_id, "pr_number": number, "branch": row.branch,
            "base_ref": row.base_ref, "pull_request_id": row.pull_request_id,
        }.items()):
            raise ValueError("审批对应的任务已变化。")
    if target.operation == "repair":
        from .local_repair import bind_local_repair

        return await bind_local_repair(manager, database, session, runtime,
                                       target.model_copy(update={"session_repo_id": key}), saved)
    execute = target.operation in {"execute", "resume"}
    if plan_id and execute:
        if not saved:
            await manager.workspaces._plan_checkout(session, plan_id, expected_binding=key,
                                                    delivery_only=False, resume_approval=False)
            await records.confirm_plan_target(session, plan_id, resume=target.operation == "resume")
        scoped, workspace = await manager.workspaces.prepare_plan(
            session, runtime, plan_id, expected_binding=key, resume_approval=bool(saved),
        )
    elif number:
        scoped, workspace = await manager.workspaces.prepare_pull(
            session, runtime, number=number, binding_id=key, task_id=row.task_id,
        )
    else:
        scoped, workspace = await manager.workspaces.prepare_checkout(
            session, runtime, row, existing=bool(saved) or target.operation == "deliver",
        )
    prepared = workspace.task
    async with database.session() as db:
        current = await dao.get_task_repository(db, session=session, task_id=row.task_id, session_repo_id=key, lock=True)
        if (not current or current.task.status not in dao.ACTIVE_TASK_STATUSES or current.task.plan_id != plan_id
                or current.pull_request_id != row.pull_request_id or prepared.session_repo_id != key
                or (number and prepared.pull_request_id != row.pull_request_id)
                or (current.branch, current.base_ref) != (prepared.branch, prepared.base_ref)):
            raise ValueError("任务、分支或关联 PR 已变化。")
        if number and not current.base_commit:
            if not current.pull or not current.pull.head_sha:
                raise ValueError("无法确认外部 PR 的初始提交。")
            current.base_commit = current.pull.head_sha
        if not all(value.strip() for value in (current.branch, current.base_ref, current.base_commit)):
            raise ValueError("任务工作区缺少分支或基准提交，不能标记为已准备。")
        current.prepared = True
        await db.flush()
        await db.refresh(current)
        payload = dao.task_repository_payload(current, await dao.submissions_for(db, current.task_id, key))
        if plan_id and execute:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id, for_update=True)
            if plan is None or plan.status not in {"pending", "executing"}:
                raise ValueError("方案状态已变化。")
            if saved and plan.status != "executing":
                raise ValueError("审批对应的方案已不在执行状态。")
            if plan.status == "pending" and not saved and not await dao.set_plan_status(
                db, plan_id, "executing", session_id=session.db_id,
            ):
                raise ValueError("方案未能开始执行。")
            payload["plan_status"] = "executing"
    bound = replace(prepared, task_id=row.task_id, plan_id=plan_id, operation=target.operation,
                    pr_number=number, pull_request_id=row.pull_request_id)
    return scoped, workspace.with_task(bound, payload)
