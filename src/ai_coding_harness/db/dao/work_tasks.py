"""Work tasks and immutable coder submissions."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ai_coding_harness.db.models import (
    AgentSession,
    ExecutionRun,
    Plan,
    PlanRepository,
    PullRequest,
    RepositoryIdentity,
    SessionRepository,
    TaskSubmission,
    TurnInterrupt,
    WorkTask,
    WorkTaskRepository,
)

if TYPE_CHECKING:
    from ai_coding_harness.session.context import Session

ACTIVE_TASK_STATUSES = frozenset({"active"})


async def active_credential_task(db: AsyncSession, *, user_id: int, session_id: int, repository_id: int, task_id: int) -> bool:
    task = WorkTaskRepository
    found = await db.scalar(select(task.task_id).join(WorkTask, WorkTask.id == task.task_id).join(
        SessionRepository, SessionRepository.id == task.session_repo_id,
    ).outerjoin(PullRequest, PullRequest.id == task.pull_request_id).where(
        SessionRepository.repository_id == repository_id, SessionRepository.session_id == session_id,
        task.task_id == task_id, WorkTask.user_id == user_id,
        WorkTask.session_id == session_id, WorkTask.status.in_(ACTIVE_TASK_STATUSES),
        or_(PullRequest.state.is_(None), PullRequest.state.not_in(("closed", "merged"))),
    ))
    return found is not None


def _task_fields(task: WorkTask) -> dict[str, Any]:
    return {
        "task_id": task.id, "user_id": task.user_id, "session_id": task.session_id,
        "plan_id": task.plan_id, "title": task.title, "status": task.status,
        "requirement_summary": task.requirement_summary, "current_summary": task.current_summary,
        "created_at": task.created_at.isoformat(), "updated_at": task.updated_at.isoformat(),
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
    }


def _repository_fields(row: WorkTaskRepository, submissions: list[TaskSubmission]) -> dict[str, Any]:
    identity = row.identity
    return {
        "session_repo_id": row.session_repo_id, "repository_id": identity.id,
        "git_platform": identity.platform, "owner": identity.owner_key, "repo": identity.name_key,
        "prepared": row.prepared, "branch": row.branch, "base_ref": row.base_ref,
        "base_commit": row.base_commit, "latest_commit_sha": row.latest_commit_sha,
        "latest_head_sha": row.latest_head_sha, "pull_request_id": row.pull_request_id,
        "pr_state": row.pull.state if row.pull else None,
        "submissions": [
            {
                "submission_id": item.id,
                "commit_sha": item.commit_sha,
                "head_sha": item.head_sha,
                "branch": item.branch,
                "base_ref": item.base_ref,
                "summary": item.summary,
                "changed_files": item.changed_files or [],
                "verification": item.verification or [],
                "created_at": item.created_at.isoformat(),
            }
            for item in submissions
        ],
    }


def task_repository_payload(row: WorkTaskRepository, submissions: list[TaskSubmission]) -> dict[str, Any]:
    """Snapshot of the explicitly selected checkout for execution and review."""
    scoped = [s for s in submissions if (s.task_id, s.session_repo_id) == (row.task_id, row.session_repo_id)]
    return {**_task_fields(row.task), **_repository_fields(row, scoped)}


def work_task_payload(task: WorkTask, submissions: list[TaskSubmission]) -> dict[str, Any]:
    grouped: dict[int, list[TaskSubmission]] = {}
    for item in submissions:
        if item.task_id == task.id:
            grouped.setdefault(item.session_repo_id, []).append(item)
    return {
        **_task_fields(task),
        "repositories": [_repository_fields(row, grouped.get(row.session_repo_id, [])) for row in task.repositories],
    }


async def submissions_for(
    db: AsyncSession,
    task_id: int,
    session_repo_id: int | None = None,
) -> list[TaskSubmission]:
    rows = await db.scalars(
        select(TaskSubmission)
        .where(TaskSubmission.task_id == task_id, True if session_repo_id is None else TaskSubmission.session_repo_id == session_repo_id)
        .order_by(TaskSubmission.id)
    )
    return list(rows)


def session_tasks(*, session_id: int, user_id: int | None):
    """Scope the complete task, including every binding, before loading its repositories."""
    if user_id is None:
        raise ValueError("任务缺少所属用户。")
    owned = select(AgentSession.id).where(
        AgentSession.id == session_id, AgentSession.user_id == user_id,
    ).exists()
    valid_plan = select(Plan.id).where(Plan.id == WorkTask.plan_id, Plan.session_id == session_id).exists()
    wrong_session = WorkTaskRepository.session_repo_id.in_(
        select(SessionRepository.id).where(SessionRepository.session_id != session_id)
    )
    return select(WorkTask).where(
        owned, WorkTask.user_id == user_id, WorkTask.session_id == session_id,
        or_(WorkTask.plan_id.is_(None), valid_plan),
        ~WorkTask.repositories.any(wrong_session),
    ).options(selectinload(WorkTask.repositories))


async def list_work_tasks(db: AsyncSession, *, session: Session, task_id: int | None = None,
                          plan_id: int | None = None, session_repo_id: int | None = None,
                          pr_number: int | None = None, limit: int | None = None,
                          include_finished: bool = False) -> list[WorkTask]:
    query = session_tasks(session_id=session.db_id, user_id=session.user_id)
    if task_id is not None:
        query = query.where(WorkTask.id == task_id)
    if plan_id is not None:
        query = query.where(WorkTask.plan_id == plan_id)
    if session_repo_id is not None:
        match = WorkTaskRepository.session_repo_id == session_repo_id
        if pr_number is not None:
            match &= WorkTaskRepository.pull.has(PullRequest.number == pr_number)
        query = query.where(WorkTask.repositories.any(match))
    elif pr_number is not None:
        raise ValueError("查询 PR 必须指定会话仓库。")
    if not (include_finished or task_id or plan_id or pr_number):
        query = query.where(WorkTask.status.in_(ACTIVE_TASK_STATUSES))
    return list(await db.scalars(query.order_by(WorkTask.id.desc()).limit(limit)))


async def list_session_task_candidates(db: AsyncSession, *, session: Session) -> list[dict[str, Any]]:
    if session.user_id is None or not session.repositories:
        return []
    tasks = await list_work_tasks(db, session=session, limit=10)
    return work_task_candidates(tasks)


async def get_task_by_id(db: AsyncSession, *, session: Session, task_id: int, lock: bool = False) -> WorkTask | None:
    query = session_tasks(session_id=session.db_id, user_id=session.user_id).where(WorkTask.id == task_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def get_task_repository(
    db: AsyncSession, *, session: Session, task_id: int, session_repo_id: int, lock: bool = False,
) -> WorkTaskRepository | None:
    if session_repo_id is None:
        raise ValueError("请明确指定任务仓库。")
    # Refresh the aggregate under the same lock. Refreshing only the joined
    # parent would expire its collection and require implicit async I/O later.
    query = session_tasks(session_id=session.db_id, user_id=session.user_id).join(WorkTask.repositories).where(
        WorkTask.id == task_id, WorkTaskRepository.session_repo_id == session_repo_id,
    )
    if lock:
        query = query.with_for_update(of=(WorkTask, WorkTaskRepository)).execution_options(populate_existing=True)
    parent = await db.scalar(query)
    if parent is None:
        return None
    return next(row for row in parent.repositories if row.session_repo_id == session_repo_id)


async def close_locked_task(db: AsyncSession, task: WorkTask, execution_id: str | None = None) -> int | None:
    """Close an owned, row-locked task and its unfinished plan in one transaction."""
    if task.status not in ACTIVE_TASK_STATUSES:
        return
    plan = None
    if task.plan_id is not None:
        plan = await db.get(Plan, task.plan_id, with_for_update=True, populate_existing=True)
        if plan is None or plan.session_id != task.session_id:
            raise ValueError("关联方案与任务会话不一致。")
    states = list(await db.scalars(select(PullRequest.state).select_from(WorkTaskRepository).outerjoin(
        PullRequest, PullRequest.id == WorkTaskRepository.pull_request_id,
    ).where(WorkTaskRepository.task_id == task.id)))
    if any(state not in (None, "merged", "closed") for state in states):
        raise ValueError("关联 PR 尚未关闭或合并。")
    executions = select(ExecutionRun.id).where(
        ExecutionRun.session_id == task.session_id,
        ExecutionRun.status.in_(("queuing", "queued", "running")),
    )
    if execution_id:
        executions = executions.where(ExecutionRun.id != execution_id)
    if await db.scalar(executions.limit(1)):
        raise ValueError("会话还有待执行或执行中的请求。")
    approvals = select(TurnInterrupt.id).where(
        TurnInterrupt.session_id == task.session_id,
        TurnInterrupt.status.in_(("pending", "submitted", "resuming")),
        TurnInterrupt.expires_at > datetime.now(UTC),
    )
    if execution_id:
        approvals = approvals.where(or_(
            TurnInterrupt.resume_execution_id.is_(None), TurnInterrupt.resume_execution_id != execution_id,
        ))
    if await db.scalar(approvals.limit(1)):
        raise ValueError("会话有挂起或待恢复的审批。")
    task.status = "closed"
    task.finished_at = datetime.now(UTC)
    changed_plan = None
    if plan is not None and plan.status not in {"done", "closed"}:
        if plan.status != "draft":
            changed_plan = plan.id
        plan.status = "closed"
        plan.finished_at = task.finished_at
    await db.flush()
    await db.refresh(task, ["updated_at"])
    return changed_plan


async def close_work_task(
    db: AsyncSession, *, session: Session, task_id: int, execution_id: str | None = None,
    expected_links: dict[int, int | None] | None = None,
    changed_plans: list[int] | None = None,
) -> WorkTask | None:
    task = await get_task_by_id(db, session=session, task_id=task_id, lock=True)
    if task is not None:
        if expected_links is not None and {r.session_repo_id: r.pull_request_id for r in task.repositories} != expected_links:
            raise ValueError("核验期间任务 PR 关联已变化。")
        changed_plan = await close_locked_task(db, task, execution_id)
        if changed_plans is not None and changed_plan is not None:
            changed_plans.append(changed_plan)
    return task


async def _live_tasks(db: AsyncSession, query, session_repo_id: int) -> list[WorkTask]:
    tasks = await db.scalars(query.where(
        WorkTask.status.in_(ACTIVE_TASK_STATUSES),
        WorkTask.repositories.any(session_repo_id=session_repo_id),
    ).order_by(WorkTask.id).with_for_update().execution_options(populate_existing=True))
    live = []
    for task in tasks:
        row = next(r for r in task.repositories if r.session_repo_id == session_repo_id)
        if row.pull is None or row.pull.state not in {"merged", "closed"}:
            live.append(task)
        else:
            await reconcile_delivery(db, task.id)
    return live


async def list_repository_tasks(
    db: AsyncSession, *, session: Session, session_repo_id: int,
) -> list[WorkTask]:
    query = session_tasks(session_id=session.db_id, user_id=session.user_id)
    return await _live_tasks(db, query.where(WorkTask.plan_id.is_(None)), session_repo_id)


async def get_task_by_plan(
    db: AsyncSession, *, session: Session, plan_id: int, lock: bool = False,
) -> WorkTask | None:
    query = session_tasks(session_id=session.db_id, user_id=session.user_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query.where(WorkTask.plan_id == plan_id))


async def get_task_by_pr(
    db: AsyncSession, *, session: Session, session_repo_id: int, pull_request_id: int,
) -> WorkTask | None:
    query = session_tasks(session_id=session.db_id, user_id=session.user_id)
    return await db.scalar(query.where(WorkTask.repositories.any(
        session_repo_id=session_repo_id, pull_request_id=pull_request_id,
    )))


def work_task_candidates(tasks: list[WorkTask]) -> list[dict[str, Any]]:
    return [{
        "task_id": task.id, "plan_id": task.plan_id, "title": task.title, "status": task.status,
        "repositories": [
            {"session_repo_id": row.session_repo_id, "branch": row.branch, "base_ref": row.base_ref}
            for row in task.repositories
        ],
    } for task in tasks]


async def _validate_pull(db: AsyncSession, pull_id: int, platform: str, owner: str, repo: str) -> None:
    pull = await db.get(PullRequest, pull_id)
    if pull is None or (pull.platform, pull.repo_owner.lower(), pull.repo_name.lower()) != (
        platform, owner.lower(), repo.lower(),
    ):
        raise ValueError("任务关联的 PR 不属于目标仓库。")


async def create_work_task(
    db: AsyncSession,
    *,
    session: Session,
    session_repo_id: int,
    plan_id: int | None = None,
    title: str,
    requirement_summary: str,
    base_ref: str = "",
    branch: str = "",
    pull_request_id: int | None = None,
    repository_ids: list[int] | None = None,
) -> WorkTask:
    query = (
        select(RepositoryIdentity)
        .join(SessionRepository, SessionRepository.repository_id == RepositoryIdentity.id)
        .join(AgentSession, AgentSession.id == SessionRepository.session_id)
        .where(SessionRepository.id == session_repo_id, AgentSession.id == session.db_id,
               AgentSession.user_id == session.user_id)
    )
    if plan_id is not None:
        query = query.join(PlanRepository, PlanRepository.session_repo_id == SessionRepository.id).join(
            Plan, Plan.id == PlanRepository.plan_id,
        ).where(Plan.id == plan_id, Plan.session_id == session.db_id)
    identity = await db.scalar(query)
    if identity is None or session.user_id is None:
        raise ValueError("任务目标仓库不属于指定用户、会话或方案。")
    if pull_request_id is not None:
        await _validate_pull(db, pull_request_id, identity.platform, identity.owner_key, identity.name_key)
    if plan_id is not None:
        repository_ids = list(await db.scalars(select(PlanRepository.session_repo_id).where(
            PlanRepository.plan_id == plan_id,
        )))
    requested = set(repository_ids or [session_repo_id])
    bindings = list(await db.scalars(select(SessionRepository.id).where(
        SessionRepository.session_id == session.db_id, SessionRepository.id.in_(requested),
    )))
    if len(bindings) != len(requested) or session_repo_id not in requested:
        raise ValueError("任务仓库必须全部属于当前会话。")
    parent = WorkTask(
        user_id=session.user_id, session_id=session.db_id, plan_id=plan_id,
        title=title, requirement_summary=requirement_summary, current_summary=requirement_summary, status="active",
    )
    for key in bindings:
        selected = key == session_repo_id
        parent.repositories.append(WorkTaskRepository(
            session_repo_id=key, base_ref=base_ref if selected else "", branch=branch if selected else "",
            pull_request_id=pull_request_id if selected else None,
        ))
    db.add(parent)
    await db.flush()
    await db.refresh(parent, ["repositories"])
    return parent


async def reconcile_delivery(db: AsyncSession, task_id: int) -> None:
    parent = await db.scalar(
        select(WorkTask).where(WorkTask.id == task_id).options(selectinload(WorkTask.repositories))
        .with_for_update().execution_options(populate_existing=True)
    )
    if parent is None or parent.status not in ACTIVE_TASK_STATUSES:
        return
    states = list(await db.scalars(select(PullRequest.state).select_from(WorkTaskRepository).outerjoin(
        PullRequest, PullRequest.id == WorkTaskRepository.pull_request_id,
    ).where(WorkTaskRepository.task_id == task_id)))
    if states and all(state == "merged" for state in states):
        parent.status = "merged"
        parent.finished_at = datetime.now(UTC)
    await db.flush()


async def update_work_task(
    db: AsyncSession, *, session: Session, task_id: int,
    current_summary: str | None = None, title: str | None = None,
) -> WorkTask | None:
    if not (title or current_summary) or any(v is not None and not v.strip() for v in (title, current_summary)):
        raise ValueError("请提供非空的标题或任务摘要。")
    task = await get_task_by_id(db, session=session, task_id=task_id, lock=True)
    if task is None:
        return None
    if current_summary is not None:
        task.current_summary = current_summary
    if title is not None:
        task.title = title
    await db.flush()
    await db.refresh(task, ["updated_at"])
    return task


async def append_task_submission(
    db: AsyncSession,
    *,
    session: Session,
    session_repo_id: int,
    plan_id: int | None = None,
    task_id: int,
    commit_sha: str,
    head_sha: str,
    branch: str,
    base_ref: str,
    summary: str,
    changed_files: list[Any] | None = None,
    verification: list[Any] | None = None,
) -> tuple[WorkTaskRepository, TaskSubmission] | None:
    row = await get_task_repository(db, session=session, session_repo_id=session_repo_id, task_id=task_id, lock=True)
    if row is None or row.task.plan_id != plan_id:
        return None
    if row.task.status not in ACTIVE_TASK_STATUSES:
        raise ValueError("已结束任务不能登记新提交。")
    branch = branch.strip()
    base_ref = base_ref.strip()
    if not branch or not base_ref:
        raise ValueError("submission 的 branch/base_ref 不能为空")
    if branch == base_ref:
        raise ValueError("submission 的 branch 与 base_ref 不能相同")
    if row.branch and row.branch != branch:
        raise ValueError(
            f"任务分支是 {row.branch!r}，不能写入来自 {branch!r} 的提交"
        )
    task_branch = row.branch or branch
    task_base = row.base_ref.strip()
    if task_base and task_base == task_branch:
        # 历史数据或调用顺序错误可能把 head 写成了 base。这里已有
        # coder 实际推送的目标分支，允许用 submission 修复这条无效值。
        task_base = ""
    if task_base and task_base != base_ref:
        raise ValueError(
            f"任务 base_ref 是 {task_base!r}，不能写入来自 {base_ref!r} 的提交"
        )
    existing = await db.scalar(select(TaskSubmission).where(
        TaskSubmission.task_id == row.task_id, TaskSubmission.session_repo_id == session_repo_id, TaskSubmission.commit_sha == commit_sha,
    ))
    if existing is not None:
        # Retrying a receipt must not roll the task back to a historical commit.
        # A later push can enrich the same submission without creating a duplicate.
        if head_sha and (existing.head_sha != commit_sha or head_sha == commit_sha):
            existing.head_sha = head_sha
        if row.latest_commit_sha == commit_sha and head_sha and (
            row.latest_head_sha != commit_sha or head_sha == commit_sha
        ):
            row.latest_head_sha = head_sha
        await db.flush()
        await db.refresh(row)
        return row, existing
    submission = TaskSubmission(
        session_repo_id=session_repo_id,
        task_id=row.task_id,
        commit_sha=commit_sha,
        head_sha=head_sha,
        branch=branch,
        base_ref=base_ref,
        summary=summary,
        changed_files=changed_files or [],
        verification=verification or [],
    )
    db.add(submission)
    row.branch = task_branch
    row.base_ref = base_ref
    # Insertion order cannot establish recency. Only a verified checkout snapshot
    # may advance an existing candidate, even when an older receipt arrives first.
    if not row.latest_commit_sha:
        row.latest_commit_sha = commit_sha
        if head_sha:
            row.latest_head_sha = head_sha
    await db.flush()
    # ``updated_at`` uses a server-side onupdate. Refresh while still inside
    # the async session so serializing the payload never triggers lazy I/O.
    await db.refresh(row)
    return row, submission


async def link_work_task_pull(
    db: AsyncSession,
    *,
    session: Session,
    session_repo_id: int,
    plan_id: int | None = None,
    task_id: int,
    pull_request_id: int,
    pushed_sha: str = "",
) -> WorkTaskRepository | None:
    row = await get_task_repository(
        db, session=session, session_repo_id=session_repo_id, task_id=task_id, lock=True,
    )
    if row is None or row.task.plan_id != plan_id:
        return None
    if row.task.status not in ACTIVE_TASK_STATUSES:
        raise ValueError("已结束任务不能修改工作目标。")
    if row.pull_request_id not in (None, pull_request_id):
        raise ValueError("该仓库已关联其他 PR，不能替换。")
    identity = row.identity
    await _validate_pull(db, pull_request_id, identity.platform, identity.owner_key, identity.name_key)
    if pushed_sha:
        pull = await db.get(PullRequest, pull_request_id, with_for_update=True, populate_existing=True)
        if row.latest_commit_sha != pushed_sha or row.latest_head_sha != pushed_sha:
            raise ValueError("关联 PR 期间任务推送版本已变化。")
        if not pull.synced_head_sha:
            pull.synced_head_sha = pushed_sha
    row.pull_request_id = pull_request_id
    await db.flush()
    await reconcile_delivery(db, task_id)
    await db.refresh(row)
    return row


__all__ = [
    "ACTIVE_TASK_STATUSES", "append_task_submission", "close_locked_task", "close_work_task", "create_work_task", "get_task_by_id",
    "get_task_by_plan", "get_task_by_pr", "get_task_repository", "link_work_task_pull", "list_repository_tasks", "list_work_tasks",
    "submissions_for", "task_repository_payload", "update_work_task", "work_task_candidates", "work_task_payload",
]
