"""Prepare a repository checkout for an already opened task."""

from contextlib import nullcontext
from dataclasses import replace

from pydantic import BaseModel, ConfigDict, Field

from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.pull_requests import PR_SOURCE_EXTERNAL, PR_SOURCE_UNKNOWN
from ai_coding_harness.db.dao.structured_plans import STRUCTURED_FORMAT
from ai_coding_harness.session.task_context import TaskOperation
from ai_coding_harness.session.workspace import check_workspace_version


class WorkTarget(BaseModel):
    """Internal repository dispatch. No user-visible task creation fields."""

    model_config = ConfigDict(extra="forbid")
    task_id: int | None = Field(default=None, gt=0)
    session_repo_id: int | None = Field(default=None, gt=0)
    plan_id: int | None = Field(default=None, gt=0)
    pr_number: int | None = Field(default=None, gt=0)
    review_id: int | None = Field(default=None, gt=0)
    operation: TaskOperation = "verify"


def _can_prepare(plan, target):
    return plan is not None and (plan.status == "executing" or (
        plan.format_version == STRUCTURED_FORMAT and target.plan_id == plan.id
        and plan.status in {"pending", "failed"}
    ))


async def repositories(db, session, task_id):
    task = await dao.get_task_by_id(db, session=session, task_id=task_id)
    return task.repositories if task else []


async def bind_work_target(manager, database, records, session, runtime, target: WorkTarget, *, saved=None, notify=None):
    key = target.session_repo_id
    if not target.task_id:
        if target.operation != "verify" or not key or target.plan_id or target.pr_number:
            raise ValueError("仅允许只读访问基础仓库。")
        return await manager.workspaces.prepare_repository(session, runtime, binding_id=key, notify=notify)
    async with database.session() as db:
        rows = await repositories(db, session, target.task_id)
        if key is None and len(rows) == 1:
            key = rows[0].session_repo_id
        row = next((item for item in rows if item.session_repo_id == key), None)
        if row is None or row.task.status not in dao.ACTIVE_TASK_STATUSES:
            raise ValueError("当前任务缺少唯一匹配的 session_repo_id。")
        check_workspace_version(row)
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
    if row.pull_request_id and not number and not row.prepared:
        raise ValueError("平台 PR 原工作区未准备，不能自动初始化。")
    if plan_id and execute:
        async with database.session() as db:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if not _can_prepare(plan, target):
                raise ValueError("方案未处于执行状态，无法准备实施工作区。")
        scoped, workspace = await manager.workspaces.prepare_plan(
            session, runtime, plan_id, expected_binding=key, resume_approval=bool(saved),
        )
    elif number:
        scoped, workspace = await manager.workspaces.prepare_pull(
            session, runtime, number=number, binding_id=key, task_id=row.task_id,
            expected_branch=row.branch, base_commit=row.base_commit, require_existing=row.prepared or bool(saved) or target.operation == "deliver",
        )
    else:
        scoped, workspace = await manager.workspaces.prepare_checkout(
            session, runtime, row, existing=bool(saved) or target.operation == "deliver",
        )
    if row.pull_request_id:
        workspace = replace(workspace, task=replace(workspace.task, pull_request_id=row.pull_request_id))
        lock = database.workspace_execution(workspace.task.repo_dir, shared=False) if row.prepared else nullcontext()
        async with lock:
            workspace = await manager.workspaces.sync_source(
                scoped, workspace, expected=saved.get("source_sha", "") if saved else None,
                allow_advance=not saved,
            )
    prepared = workspace.task
    async with database.session() as db:
        current = await dao.get_task_repository(db, session=session, task_id=row.task_id, session_repo_id=key, lock=True)
        if (not current or current.task.status not in dao.ACTIVE_TASK_STATUSES or current.task.plan_id != plan_id
                or current.pull_request_id != row.pull_request_id or prepared.session_repo_id != key
                or (number and prepared.pull_request_id != row.pull_request_id)
                or (current.branch, current.base_ref) != (prepared.branch, prepared.base_ref)):
            raise ValueError("任务、分支或关联 PR 已变化。")
        if not all(value.strip() for value in (current.branch, current.base_ref, current.base_commit)):
            raise ValueError("任务工作区缺少分支或基准提交，不能标记为已准备。")
        if not current.prepared:
            raise ValueError("任务工作树尚未完成准备，不能绑定。")
        await db.flush()
        await db.refresh(current)
        payload = dao.task_repository_payload(current, await dao.submissions_for(db, current.task_id, key))
        if plan_id and execute:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id, for_update=True)
            if not _can_prepare(plan, target):
                raise ValueError("方案状态已变化。")
            payload["plan_status"] = plan.status
    bound = replace(prepared, task_id=row.task_id, plan_id=plan_id, operation=target.operation,
                    pr_number=number, pull_request_id=row.pull_request_id)
    return scoped, workspace.with_task(bound, payload)
