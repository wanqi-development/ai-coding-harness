"""Work tasks and immutable coder submissions."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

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

ACTIVE_TASK_STATUSES = frozenset({"active", "pr_open"})


async def active_credential_task(db: AsyncSession, *, user_id: int, session_id: int, repository_id: int, task_id: int) -> bool:
    task = WorkTaskRepository
    found = await db.scalar(select(task.id).join(
        SessionRepository, SessionRepository.id == task.session_repo_id,
    ).outerjoin(PullRequest, PullRequest.id == task.pull_request_id).where(
        SessionRepository.repository_id == repository_id, SessionRepository.session_id == session_id,
        task.id == task_id, task.user_id == user_id,
        task.session_id == session_id, task.status.in_(ACTIVE_TASK_STATUSES),
        or_(PullRequest.state.is_(None), PullRequest.state.not_in(("closed", "merged"))),
    ))
    return found is not None


def work_task_payload(
    task: WorkTaskRepository,
    submissions: list[TaskSubmission],
) -> dict[str, Any]:
    return {
        "task_id": task.id,
        "source": task.task.source,
        "delivery_status": task.delivery_status,
        "prepared": task.prepared,
        "user_id": task.user_id,
        "session_id": task.session_id,
        "session_repo_id": task.session_repo_id,
        "git_platform": task.git_platform,
        "owner": task.owner,
        "repo": task.repo,
        "plan_id": task.plan_id,
        "title": task.title,
        "requirement_summary": task.requirement_summary,
        "current_summary": task.current_summary,
        "status": task.status,
        "branch": task.branch,
        "base_ref": task.base_ref,
        "latest_commit_sha": task.latest_commit_sha,
        "latest_head_sha": task.latest_head_sha,
        "pull_request_id": task.pull_request_id,
        "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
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


def _session_tasks(session: Session):
    if session.user_id is None:
        raise ValueError("任务缺少所属用户。")
    return select(WorkTaskRepository).join(SessionRepository, SessionRepository.id == WorkTaskRepository.session_repo_id).where(
        WorkTaskRepository.user_id == session.user_id, WorkTaskRepository.session_id == session.db_id,
        SessionRepository.session_id == session.db_id,
    )


async def list_session_task_candidates(db: AsyncSession, *, session: Session) -> list[dict[str, Any]]:
    """Read bounded candidates without refreshing PRs or changing task state."""
    if session.user_id is None or not session.repositories:
        return []
    rows = await db.scalars(_session_tasks(session).where(
        WorkTaskRepository.session_repo_id.in_(session.repositories),
        WorkTaskRepository.status.in_(ACTIVE_TASK_STATUSES),
    ).order_by(WorkTaskRepository.id.desc()).limit(10))
    return [{
        "task_id": row.id, "session_repo_id": row.session_repo_id,
        "plan_id": row.plan_id, "status": row.status, "branch": row.branch,
        "base_ref": row.base_ref,
    } for row in rows]


async def get_task_by_id(
    db: AsyncSession, *, session: Session, task_id: int, session_repo_id: int | None = None,
    lock: bool = False,
) -> WorkTaskRepository | None:
    """An explicit ID may refer to a plan task, a PR task or a direct task."""
    query = _session_tasks(session).where(WorkTaskRepository.id == task_id)
    if session_repo_id is not None:
        query = query.where(WorkTaskRepository.session_repo_id == session_repo_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def _finish_task(db: AsyncSession, task: WorkTaskRepository, status: str, execution_id: str | None) -> None:
    """Validate a terminal transition while the caller holds the task row lock."""
    if task.plan_id is not None:
        plan = await db.get(Plan, task.plan_id, with_for_update=True)
        if plan is None or plan.session_id != task.session_id or plan.status not in {"done", "failed", "closed"}:
            raise ValueError("关联方案尚未结束，请先处理该方案。")
    states = list(await db.scalars(select(PullRequest.state).select_from(WorkTaskRepository).outerjoin(
        PullRequest, PullRequest.id == WorkTaskRepository.pull_request_id,
    ).where(WorkTaskRepository.task_id == task.id)))
    if any(state not in (None, "merged", "closed") for state in states):
        raise ValueError("关联 PR 尚未关闭或合并，请先处理该 PR。")
    if status == "merged" and (not states or any(state != "merged" for state in states)):
        raise ValueError("只有全部仓库的关联 PR 已合并的任务才能标记 merged。")
    executions = select(ExecutionRun.id).where(
        ExecutionRun.session_id == task.session_id,
        ExecutionRun.status.in_(("queuing", "queued", "running")),
    )
    if execution_id:
        executions = executions.where(ExecutionRun.id != execution_id)
    if await db.scalar(executions.limit(1)):
        raise ValueError("会话还有待执行或执行中的请求，请结束后再关闭任务。")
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
        raise ValueError("会话有挂起或待恢复的审批，请先处理审批。")
    task.status = status
    task.finished_at = datetime.now(UTC)


async def close_work_task(
    db: AsyncSession, *, session: Session, task_id: int, execution_id: str | None = None,
) -> WorkTaskRepository | None:
    task = await get_task_by_id(db, session=session, task_id=task_id, lock=True)
    if task is None:
        return None
    return await update_work_task(
        db, session=session, task_id=task_id, session_repo_id=task.session_repo_id,
        plan_id=task.plan_id, status="closed", execution_id=execution_id,
    )


async def _live_tasks(db: AsyncSession, query) -> list[WorkTaskRepository]:
    """Reconcile terminal PR states without choosing a task by recency."""
    tasks = await db.scalars(query.where(WorkTaskRepository.status.in_(ACTIVE_TASK_STATUSES)).order_by(WorkTaskRepository.id)
                             .with_for_update().execution_options(populate_existing=True))
    live = []
    for task in tasks:
        pull = await db.get(PullRequest, task.pull_request_id) if task.pull_request_id is not None else None
        if pull is None or pull.state not in {"merged", "closed"}:
            live.append(task)
        else:
            await reconcile_delivery(db, task.id)
    return live


async def list_repository_tasks(
    db: AsyncSession, *, session: Session, session_repo_id: int,
) -> list[WorkTaskRepository]:
    """Ordinary repository work is independent of all plan worktrees."""
    return await _live_tasks(db, _session_tasks(session).where(
        WorkTaskRepository.session_repo_id == session_repo_id, WorkTaskRepository.plan_id.is_(None),
    ))


async def _unique_live_task(db: AsyncSession, query) -> WorkTaskRepository | None:
    tasks = await _live_tasks(db, query)
    if len(tasks) > 1:
        ids = "、".join(f"#{task.id}" for task in tasks)
        raise ValueError(f"目标匹配多个活跃任务（{ids}），请明确指定任务。")
    return tasks[0] if tasks else None


async def get_task_by_plan(
    db: AsyncSession, *, session: Session, session_repo_id: int, plan_id: int,
) -> WorkTaskRepository | None:
    return await _unique_live_task(db, _session_tasks(session).where(
        WorkTaskRepository.session_repo_id == session_repo_id, WorkTaskRepository.plan_id == plan_id,
    ))


async def get_task_by_pr(
    db: AsyncSession, *, session: Session, session_repo_id: int, pull_request_id: int,
) -> WorkTaskRepository | None:
    return await _unique_live_task(db, _session_tasks(session).where(
        WorkTaskRepository.session_repo_id == session_repo_id, WorkTaskRepository.pull_request_id == pull_request_id,
    ))


def work_task_candidates(tasks: list[WorkTaskRepository]) -> list[dict[str, Any]]:
    return [{"task_id": task.id, "title": task.title, "branch": task.branch} for task in tasks]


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
    status: str = "active",
    repository_ids: list[int] | None = None,
) -> WorkTaskRepository:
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
        await db.get(Plan, plan_id, with_for_update=True)
        prior = await db.scalar(_session_tasks(session).where(
            WorkTaskRepository.plan_id == plan_id, WorkTaskRepository.session_repo_id == session_repo_id,
        ))
        if prior is not None:
            return prior
        repository_ids = list(await db.scalars(select(PlanRepository.session_repo_id).where(
            PlanRepository.plan_id == plan_id,
        )))
    requested = set(repository_ids or [session_repo_id])
    bindings = (await db.execute(select(SessionRepository.id, RepositoryIdentity).join(
        RepositoryIdentity, RepositoryIdentity.id == SessionRepository.repository_id,
    ).where(SessionRepository.session_id == session.db_id, SessionRepository.id.in_(requested)))).all()
    if len(bindings) != len(requested) or session_repo_id not in requested:
        raise ValueError("任务仓库必须全部属于当前会话。")
    parent = WorkTask(
        user_id=session.user_id, session_id=session.db_id, plan_id=plan_id,
        source="plan" if plan_id is not None else "pr" if pull_request_id else "document",
        title=title, requirement_summary=requirement_summary, current_summary=requirement_summary, status=status,
    )
    rows = {}
    for key, repo in bindings:
        selected = key == session_repo_id
        rows[key] = WorkTaskRepository(
            task=parent, session_repo_id=key, git_platform=repo.platform, owner=repo.owner_key,
            repo=repo.name_key, base_ref=base_ref if selected else "", branch=branch if selected else "",
            pull_request_id=pull_request_id if selected else None, delivery_status=status if selected else "active",
        )
    db.add(parent)
    await db.flush()
    return rows[session_repo_id]


async def reconcile_delivery(db: AsyncSession, task_id: int) -> None:
    parent = await db.get(WorkTask, task_id, with_for_update=True, populate_existing=True)
    if parent is None or parent.status not in ACTIVE_TASK_STATUSES:
        return
    rows = (await db.execute(select(WorkTaskRepository, PullRequest.state).outerjoin(
        PullRequest, PullRequest.id == WorkTaskRepository.pull_request_id,
    ).where(WorkTaskRepository.task_id == task_id))).all()
    for repo, state in rows:
        repo.delivery_status = "pr_open" if state == "open" else state or "active"
    if rows and all(state == "merged" for _, state in rows):
        parent.status = "merged"
        parent.finished_at = datetime.now(UTC)
    elif any(state in {"open", "merged"} for _, state in rows):
        parent.status = "pr_open"
    await db.flush()


async def update_work_task(
    db: AsyncSession,
    *,
    session: Session,
    session_repo_id: int,
    plan_id: int | None = None,
    task_id: int,
    current_summary: str | None = None,
    status: str | None = None,
    title: str | None = None,
    branch: str | None = None,
    base_ref: str | None = None,
    pull_request_id: int | None = None,
    execution_id: str | None = None,
) -> WorkTaskRepository | None:
    task = await get_task_by_id(db, session=session, session_repo_id=session_repo_id, task_id=task_id, lock=True)
    if task is None or task.plan_id != plan_id:
        return None
    if status is not None and status not in {*ACTIVE_TASK_STATUSES, "merged", "closed", "cancelled"}:
        raise ValueError("任务状态无效。")
    if task.status not in ACTIVE_TASK_STATUSES:
        if status in ACTIVE_TASK_STATUSES or pull_request_id is not None or branch is not None or base_ref is not None:
            raise ValueError("已结束任务不能重新激活或修改工作目标。")
        if status is not None:
            return task
    if status in {"merged", "closed", "cancelled"}:
        await _finish_task(db, task, status, execution_id)
    if current_summary is not None:
        task.current_summary = current_summary
    if title is not None:
        task.title = title
    if branch is not None:
        task.branch = branch
    if base_ref is not None:
        task.base_ref = base_ref
    if pull_request_id is not None:
        await _validate_pull(db, pull_request_id, task.git_platform, task.owner, task.repo)
        task.pull_request_id = pull_request_id
    if status in ACTIVE_TASK_STATUSES:
        task.status = status
        task.delivery_status = status
    await db.flush()
    await db.refresh(task)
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
    merged_summary: str,
    changed_files: list[Any] | None = None,
    verification: list[Any] | None = None,
) -> tuple[WorkTaskRepository, TaskSubmission] | None:
    task = await get_task_by_id(db, session=session, session_repo_id=session_repo_id, task_id=task_id, lock=True)
    if task is None or task.plan_id != plan_id:
        return None
    if task.status not in ACTIVE_TASK_STATUSES:
        raise ValueError("已结束任务不能登记新提交。")
    branch = branch.strip()
    base_ref = base_ref.strip()
    if not branch or not base_ref:
        raise ValueError("submission 的 branch/base_ref 不能为空")
    if branch == base_ref:
        raise ValueError("submission 的 branch 与 base_ref 不能相同")
    if task.branch and task.branch != branch:
        raise ValueError(
            f"任务分支是 {task.branch!r}，不能写入来自 {branch!r} 的提交"
        )
    task_branch = task.branch or branch
    task_base = task.base_ref.strip()
    if task_base and task_base == task_branch:
        # 历史数据或调用顺序错误可能把 head 写成了 base。这里已有
        # coder 实际推送的目标分支，允许用 submission 修复这条无效值。
        task_base = ""
    if task_base and task_base != base_ref:
        raise ValueError(
            f"任务 base_ref 是 {task_base!r}，不能写入来自 {base_ref!r} 的提交"
        )
    existing = await db.scalar(select(TaskSubmission).where(
        TaskSubmission.task_id == task.id, TaskSubmission.session_repo_id == session_repo_id, TaskSubmission.commit_sha == commit_sha,
    ))
    if existing is not None:
        # Retrying a receipt must not roll the task back to a historical commit.
        # A later push can enrich the same submission without creating a duplicate.
        if head_sha and (existing.head_sha != commit_sha or head_sha == commit_sha):
            existing.head_sha = head_sha
        if task.latest_commit_sha == commit_sha:
            if head_sha and (task.latest_head_sha != commit_sha or head_sha == commit_sha):
                task.latest_head_sha = head_sha
            task.current_summary = merged_summary or summary
        await db.flush()
        await db.refresh(task)
        return task, existing
    submission = TaskSubmission(
        session_repo_id=session_repo_id,
        task_id=task.id,
        commit_sha=commit_sha,
        head_sha=head_sha,
        branch=branch,
        base_ref=base_ref,
        summary=summary,
        changed_files=changed_files or [],
        verification=verification or [],
    )
    db.add(submission)
    task.branch = task_branch
    task.base_ref = base_ref
    task.latest_commit_sha = commit_sha
    if head_sha:
        task.latest_head_sha = head_sha
    task.current_summary = merged_summary or summary
    await db.flush()
    # ``updated_at`` uses a server-side onupdate. Refresh while still inside
    # the async session so serializing the payload never triggers lazy I/O.
    await db.refresh(task)
    return task, submission


async def link_work_task_pull(
    db: AsyncSession,
    *,
    session: Session,
    session_repo_id: int,
    plan_id: int | None = None,
    task_id: int,
    pull_request_id: int,
) -> WorkTaskRepository | None:
    return await update_work_task(
        db,
        session=session, session_repo_id=session_repo_id, plan_id=plan_id,
        task_id=task_id,
        pull_request_id=pull_request_id,
        status="pr_open",
    )


__all__ = [
    "ACTIVE_TASK_STATUSES", "append_task_submission", "close_work_task", "create_work_task", "get_task_by_id",
    "get_task_by_plan", "get_task_by_pr", "link_work_task_pull", "list_repository_tasks",
    "submissions_for", "update_work_task", "work_task_candidates", "work_task_payload",
]
