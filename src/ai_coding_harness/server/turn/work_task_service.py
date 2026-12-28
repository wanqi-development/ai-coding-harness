"""Resolve a single openWorkTask target without preparing a checkout."""

from sqlalchemy import select

from ai_coding_harness.agent.target_scope import BindingError
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.pull_requests import (
    PR_SOURCE_EXTERNAL,
    PR_SOURCE_OWNED,
    PR_SOURCE_UNKNOWN,
)
from ai_coding_harness.db.models import (
    ExecutionRun,
    PlanRepository,
    PullRequest,
    WorkTaskRepository,
)
from ai_coding_harness.server.output_run_context import current_execution_id
from ai_coding_harness.server.pull_tracking import refresh_task_pulls
from ai_coding_harness.tools.pr_client import PrLookupError


async def _plan_task(db, session, plan_id, bound_id):
    # Serialize the lookup and insert on the existing plan, even before a task exists.
    plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id, for_update=True)
    if plan is None:
        raise ValueError("本会话未找到该方案。")
    keys = list(await db.scalars(select(PlanRepository.session_repo_id).where(
        PlanRepository.plan_id == plan_id,
    ).order_by(PlanRepository.position)))
    if not keys:
        raise ValueError("方案没有绑定仓库。")
    task = await dao.get_task_by_plan(db, session=session, plan_id=plan_id)
    if task is not None:
        if {row.session_repo_id for row in task.repositories} != set(keys):
            raise ValueError("方案与原任务的仓库范围不一致。")
        return task
    if bound_id:
        raise BindingError("TARGET_MISMATCH", "本轮不能切换到其他任务。")
    if plan.status not in {"awaiting_confirmation", "pending", "executing", "failed"}:
        raise ValueError("当前方案状态不允许创建任务。")
    return await dao.create_work_task(
        db, session=session, session_repo_id=keys[0], plan_id=plan_id, title=f"方案 #{plan_id}",
        requirement_summary=plan.title or f"方案 #{plan_id}",
    )


async def _document_task(db, session, document):
    keys = document["session_repo_ids"]
    summary = document["requirement"].strip()
    # One execution can bind only one task. Persist that association atomically
    # so a worker retry after commit cannot duplicate the document task.
    execution_id = current_execution_id.get()
    run = None
    if execution_id:
        run = await db.scalar(select(ExecutionRun).where(
            ExecutionRun.id == execution_id, ExecutionRun.session_id == session.db_id,
        ).with_for_update())
        if run is None:
            raise ValueError("无法核验当前执行记录。")
        if run.task_id is not None:
            task = await dao.get_task_by_id(db, session=session, task_id=run.task_id)
            if (not task or task.plan_id is not None or task.requirement_summary != summary
                    or {row.session_repo_id for row in task.repositories} != set(keys)):
                raise BindingError("TARGET_MISMATCH", "当前执行已关联其他任务。")
            return task
    task = await dao.create_work_task(
        db, session=session, session_repo_id=keys[0], repository_ids=keys,
        title=summary[:100], requirement_summary=summary,
    )
    if run is not None:
        run.task_id = task.id
    return task


async def _pull_task(db, session, key, pull_id, bound_id):
    pull = await db.get(PullRequest, pull_id, with_for_update=True)
    if pull is None or pull.state != "open":
        raise ValueError("PR 状态已变化。")
    linked = await db.scalar(select(WorkTaskRepository.task_id).where(WorkTaskRepository.pull_request_id == pull.id))
    if linked is not None:
        task = await dao.get_task_by_pr(db, session=session, session_repo_id=key, pull_request_id=pull.id)
        if task is None:
            raise ValueError("PR 原任务不属于当前用户、会话或仓库。")
        return task
    if pull.source in PR_SOURCE_OWNED or pull.plan_id or bound_id:
        raise ValueError("无法核对平台 PR 的原任务，拒绝另建任务。")
    if pull.source == PR_SOURCE_UNKNOWN:
        # The remote lookup succeeded and the locked local lookup found no ownership.
        pull.source = PR_SOURCE_EXTERNAL
    if pull.source != PR_SOURCE_EXTERNAL or not pull.head_ref or not pull.base_ref or not pull.head_sha:
        raise ValueError("PR 缺少可核验的来源或分支。")
    return await dao.create_work_task(
        db, session=session, session_repo_id=key, title=pull.title or f"PR #{pull.number}",
        requirement_summary=pull.title or f"PR #{pull.number}", pull_request_id=pull.id,
        branch=pull.head_ref, base_ref=pull.base_ref,
    )


async def open_task(manager, database, session, target, scope):
    task_id, plan_id = target.get("task_id"), target.get("plan_id")
    key, number = target.get("session_repo_id"), target.get("pr_number")
    document = target.get("document")
    if scope.failure and scope.task_id and task_id != scope.task_id:
        raise BindingError("TARGET_MISMATCH", "本轮已指定其他任务编号。")
    if scope.task_id and (document or task_id and task_id != scope.task_id):
        raise BindingError("TARGET_MISMATCH", "本轮不能切换到其他任务。")
    if not scope.task_id:
        scope.select(task_id=task_id, plan_id=plan_id, session_repo_id=key, pr_number=number)
    if task_id or plan_id:
        await refresh_task_pulls(database, session, task_id=task_id, plan_id=plan_id,
                                 factory=lambda scoped: manager.workspaces.pull_tracker(scoped))
    if number:
        tracker = manager.workspaces.pull_tracker(session.for_repository(key))
        try:
            _, pull = await tracker.lookup(number)
        except PrLookupError as exc:
            raise ValueError(str(exc)) from exc
        if pull.state != "open":
            raise ValueError("PR 已结束，不能打开工作任务。")
    async with database.session() as db:
        if plan_id:
            task = await _plan_task(db, session, plan_id, scope.task_id)
        elif document:
            task = await _document_task(db, session, document)
        elif number:
            task = await _pull_task(db, session, key, pull.id, scope.task_id)
        else:
            task = await dao.get_task_by_id(db, session=session, task_id=task_id)
        if not task or not task.repositories or task.status not in dao.ACTIVE_TASK_STATUSES:
            raise ValueError("当前会话没有匹配的活跃任务。")
        if scope.task_id and task.id != scope.task_id:
            raise BindingError("TARGET_MISMATCH", "本轮不能切换到其他任务。")
        result = {
            "task_id": task.id, "plan_id": task.plan_id, "status": task.status,
            "repositories": [
                {"session_repo_id": row.session_repo_id, "repo": row.identity.name_key,
                 "prepared": row.prepared, "branch": row.branch,
                 "pr_state": row.pull.state if row.pull else None} for row in task.repositories
            ],
        }
    scope.task_id, scope.plan_id, scope.pr_number = result["task_id"], None, None
    scope.session_repo_id = None
    scope.failure = None
    return result
