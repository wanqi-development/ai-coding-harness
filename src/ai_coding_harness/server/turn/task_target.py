"""Resolve a logical task before preparing a repository checkout."""

from dataclasses import replace

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ai_coding_harness.agent.target_scope import BindingError
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.pull_requests import (
    PR_SOURCE_EXTERNAL,
    PR_SOURCE_OWNED,
    PR_SOURCE_UNKNOWN,
)
from ai_coding_harness.db.models import PlanRepository, PullRequest, WorkTaskRepository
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


async def open_task(manager, database, session, target, scope):
    """Resolve ownership without starting a plan, changing a branch or granting write access."""
    task_id, plan_id = target.get("task_id"), target.get("plan_id")
    key, number = target.get("session_repo_id"), target.get("pr_number")
    document = target.get("document")
    if scope.failure and scope.task_id and task_id != scope.task_id:
        raise BindingError("TARGET_MISMATCH", "请先核对原任务编号。")
    if scope.task_id and (document or task_id and task_id != scope.task_id):
        raise BindingError("TARGET_MISMATCH", "本轮不能切换到其他任务。")
    if not scope.task_id:
        scope.select(task_id=task_id, plan_id=plan_id, session_repo_id=key, pr_number=number)
    pull = None
    if number:
        tracker = manager.workspaces.pull_tracker(session.for_repository(key))
        _, pull = await tracker.lookup(number)
        if pull.state != "open":
            raise ValueError("PR 已结束，不能打开工作任务。")
    async with database.session() as db:
        if plan_id:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id, for_update=True)
            if plan is None:
                raise ValueError("本会话未找到该方案。")
            key = await db.scalar(select(PlanRepository.session_repo_id).where(
                PlanRepository.plan_id == plan_id,
            ).order_by(PlanRepository.position))
            if not key:
                raise ValueError("方案没有绑定仓库。")
            parent = await dao.get_task_by_plan(db, session=session, plan_id=plan_id)
            task_id = parent.id if parent else None
            if task_id is None and not scope.task_id:
                if plan.status in {"done", "closed", "draft"}:
                    raise ValueError("当前方案状态不允许创建任务。")
                task_id = (await dao.create_work_task(
                    db, session=session, session_repo_id=key, plan_id=plan_id, title=f"方案 #{plan_id}",
                    requirement_summary=plan.title or f"方案 #{plan_id}",
                )).id
        elif document:
            keys = document["session_repo_ids"]
            summary = document["requirement"].strip()
            task_id = (await dao.create_work_task(
                db, session=session, session_repo_id=keys[0], repository_ids=keys,
                title=summary[:100], requirement_summary=summary,
            )).id
        elif pull:
            pull = await db.get(PullRequest, pull.id, with_for_update=True)
            if pull is None or pull.state != "open":
                raise ValueError("PR 状态已变化。")
            linked = await db.scalar(select(WorkTaskRepository).where(WorkTaskRepository.pull_request_id == pull.id))
            if linked is not None:
                if (linked.task.session_id, linked.task.user_id, linked.session_repo_id) != (session.db_id, session.user_id, key):
                    raise ValueError("PR 原任务不属于当前用户、会话或仓库。")
                task_id = linked.task_id
            elif pull.source in PR_SOURCE_OWNED or pull.plan_id or scope.task_id:
                raise ValueError("无法核对平台 PR 的原任务，拒绝另建任务。")
            else:
                if pull.source == PR_SOURCE_UNKNOWN:
                    # Remote lookup and the locked ownership lookup both succeeded.
                    pull.source = PR_SOURCE_EXTERNAL
                if pull.source != PR_SOURCE_EXTERNAL or not pull.head_ref or not pull.base_ref or not pull.head_sha:
                    raise ValueError("PR 缺少可核验的来源或分支。")
                task_id = (await dao.create_work_task(
                    db, session=session, session_repo_id=key, title=pull.title or f"PR #{number}",
                    requirement_summary=pull.title or f"PR #{number}", pull_request_id=pull.id,
                    branch=pull.head_ref, base_ref=pull.base_ref, status="pr_open",
                )).id
        parent = await dao.get_task_by_id(db, session=session, task_id=task_id)
        if not parent or not parent.repositories or parent.status not in dao.ACTIVE_TASK_STATUSES:
            raise ValueError("当前会话没有匹配的活跃任务。")
        if scope.task_id and task_id != scope.task_id:
            raise BindingError("TARGET_MISMATCH", "本轮不能切换到其他任务。")
        result = {"task_id": parent.id, "plan_id": parent.plan_id, "status": parent.status,
                  "repositories": [
                      {"session_repo_id": row.session_repo_id, "repo": row.identity.name_key,
                       "prepared": row.prepared, "branch": row.branch,
                       "pr_state": row.pull.state if row.pull else None} for row in parent.repositories
                  ]}
    scope.task_id, scope.plan_id, scope.pr_number = task_id, None, None
    scope.session_repo_id = None
    scope.failure = None
    return result


async def bind_work_target(manager, database, records, session, runtime, target: WorkTarget, *, saved=None, scope=None):
    key = target.session_repo_id
    if not target.task_id:
        if target.operation != "verify" or not key or target.plan_id or target.pr_number:
            raise ValueError("仅允许只读访问基础仓库。")
        return await manager.workspaces.prepare_repository(session, runtime, binding_id=key)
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
