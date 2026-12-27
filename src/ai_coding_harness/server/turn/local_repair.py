"""Bind review repairs by durable task identity while preserving local progress."""

import re
import shlex
from dataclasses import dataclass, replace

from sqlalchemy import func, or_, select

from ai_coding_harness.agent.target_scope import BindingError
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import (
    PlanCheckout,
    PullRequest,
    Review,
    TaskSubmission,
    TaskSubmissionDelivery,
    WorkTaskRepository,
)
from ai_coding_harness.session.workspace import Workspace


@dataclass(frozen=True)
class WorkspaceHead:
    head_ref: str
    head_sha: str


async def read_workspace_head(backend, repo_dir: str) -> WorkspaceHead:
    """Read binding identity without hashing or reading workspace file contents."""
    root = shlex.quote(repo_dir)
    result = await backend.aexecute(
        f"set -eu\ngit -C {root} symbolic-ref --quiet --short HEAD\n"
        f"git -C {root} rev-parse --verify HEAD", timeout=30,
    )
    lines = str(result.output or "").strip().splitlines()
    if result.exit_code != 0 or len(lines) != 2 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", lines[-1]):
        raise BindingError("WORKSPACE_UNAVAILABLE", "无法读取任务分支及本地提交，请检查原工作区。")
    return WorkspaceHead(lines[0], lines[1])


@dataclass(frozen=True)
class RepairCandidate:
    task_id: int
    plan_id: int | None
    binding_id: int
    pull_request_id: int | None
    review_id: int
    submission_id: int | None
    branch: str
    base_ref: str
    base_sha: str
    reviewed_sha: str
    revision: str
    progress_sha: str
    pr_number: int | None = None


async def _resolve(db, session, target, review_id, saved):
    selected = None
    if target.task_id is not None:
        selected = await dao.get_task_by_id(db, session=session, task_id=target.task_id, session_repo_id=target.session_repo_id)
        if selected is None:
            raise BindingError("TARGET_MISMATCH", "未找到本会话指定的任务。")
    query = select(Review).where(Review.session_id == session.db_id, Review.status == "completed")
    if review_id is not None:
        query = query.where(Review.id == review_id)
    elif selected is not None:
        submissions = select(TaskSubmission.id).where(TaskSubmission.task_id == selected.id, TaskSubmission.session_repo_id == selected.session_repo_id)
        commits = select(TaskSubmission.commit_sha).where(TaskSubmission.task_id == selected.id, TaskSubmission.session_repo_id == selected.session_repo_id)
        sources = [Review.submission_id.in_(submissions), Review.head_sha.in_(commits)]
        if selected.pull_request_id is not None:
            sources.append(Review.pull_request_id == selected.pull_request_id)
        query = query.where(or_(*sources))
    elif target.plan_id is not None:
        query = query.where(Review.plan_id == target.plan_id)
    reviews = list(await db.scalars(query.order_by(Review.id.desc()).limit(2)))
    if len(reviews) != 1:
        raise BindingError("REVIEW_TARGET_AMBIGUOUS", f"请明确已完成的审查编号，候选为 {[r.id for r in reviews]}。")
    review = reviews[0]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", review.head_sha):
        raise BindingError("HEAD_CHANGED", "审查缺少完整提交标识，请重新核对。")
    linked = set(await db.scalars(select(TaskSubmissionDelivery.submission_id).where(
        TaskSubmissionDelivery.review_id == review.id,
    )))
    if review.submission_id is not None:
        linked.add(review.submission_id)
    if len(linked) > 1:
        raise BindingError("REVIEW_TARGET_AMBIGUOUS", "审查关联存在冲突，请核对记录。")
    candidates = select(WorkTaskRepository, TaskSubmission).outerjoin(
        TaskSubmission, (TaskSubmission.task_id == WorkTaskRepository.id) & (TaskSubmission.session_repo_id == WorkTaskRepository.session_repo_id) & (TaskSubmission.commit_sha == review.head_sha),
    ).where(WorkTaskRepository.session_id == session.db_id, WorkTaskRepository.user_id == session.user_id)
    if selected is not None:
        candidates = candidates.where(WorkTaskRepository.id == selected.id, WorkTaskRepository.session_repo_id == selected.session_repo_id)
    if review.plan_id is not None:
        candidates = candidates.where(WorkTaskRepository.plan_id == review.plan_id)
    if linked:
        candidates = candidates.where(TaskSubmission.id.in_(linked))
    elif review.pull_request_id is not None:
        candidates = candidates.where(WorkTaskRepository.pull_request_id == review.pull_request_id)
    else:
        candidates = candidates.where(TaskSubmission.id.is_not(None))
    rows = (await db.execute(candidates.limit(2).with_for_update(of=WorkTaskRepository))).all()
    if len(rows) != 1:
        raise BindingError("REVIEW_TARGET_AMBIGUOUS", "审查无法关联唯一任务，请核对 task_id 及审查来源。")
    task, submission = rows[0]
    if (task.status not in dao.ACTIVE_TASK_STATUSES or task.session_repo_id not in session.repositories
            or target.task_id not in (None, task.id) or target.plan_id not in (None, task.plan_id)
            or target.session_repo_id not in (None, task.session_repo_id)
            or (review.pull_request_id is not None and review.pull_request_id != task.pull_request_id)
            or (submission is not None and (submission.branch, submission.base_ref) != (task.branch, task.base_ref))):
        raise BindingError("TARGET_MISMATCH", "请核对原任务、仓库、审查关联及分支。")
    open_pull_ids = list(await db.scalars(select(PullRequest.id).where(
        PullRequest.platform == task.git_platform, func.lower(PullRequest.repo_owner) == task.owner.lower(),
        func.lower(PullRequest.repo_name) == task.repo.lower(), PullRequest.state == "open",
        PullRequest.head_ref == task.branch,
    ).limit(10)))
    if any(pull_id != task.pull_request_id for pull_id in open_pull_ids):
        raise BindingError("OPEN_PR", "该任务分支存在未关联到任务的开放 PR，请先核对任务关联。")
    base_sha = ""
    if task.plan_id is not None:
        checkout = await db.get(PlanCheckout, (task.plan_id, task.session_repo_id))
        if not checkout or checkout.base_ref != task.base_ref:
            raise BindingError("CHECKOUT_MISSING", "原方案工作区记录缺失或分支不符，请核对。")
        base_sha = checkout.base_commit
    number = None
    if task.pull_request_id is not None and task.task.source == "pr":
        pull = await db.get(PullRequest, task.pull_request_id)
        if (pull is None or pull.state != "open" or (pull.platform, pull.repo_owner.lower(), pull.repo_name.lower())
                != (task.git_platform, task.owner.lower(), task.repo.lower())):
            raise BindingError("TARGET_MISMATCH", "任务关联的 PR 已结束或仓库不符。")
        number = pull.number
    submissions = await dao.submissions_for(db, task.id, task.session_repo_id)
    candidate = RepairCandidate(
        task.id, task.plan_id, task.session_repo_id, task.pull_request_id,
        review.id, submission.id if submission else None, task.branch, task.base_ref,
        base_sha, review.head_sha, review.code_revision, task.latest_commit_sha or review.head_sha, number,
    )
    return candidate, dao.work_task_payload(task, submissions)


async def bind_local_repair(manager, database, session, runtime, target, saved):
    async with database.session() as db:
        candidate, _ = await _resolve(db, session, target, target.review_id, saved)
    if isinstance(runtime, Workspace):
        if (runtime.task.task_id != candidate.task_id
                or runtime.task.session_repo_id != candidate.binding_id
                or runtime.task.branch != candidate.branch
                or runtime.task.review_id not in (None, candidate.review_id)):
            raise BindingError("TARGET_MISMATCH", "本轮已有工作区，不能切换任务或审查目标。")
        scoped, workspace = session, runtime
    elif candidate.plan_id is not None:
        scoped, workspace = await manager.workspaces.prepare_plan(
            session, runtime, candidate.plan_id, expected_binding=candidate.binding_id, delivery_only=True,
        )
    elif candidate.pr_number is not None:
        scoped, workspace = await manager.workspaces.prepare_pull(
            session, runtime, number=candidate.pr_number, binding_id=candidate.binding_id, task_id=candidate.task_id,
        )
    else:
        async with database.session() as db:
            row = await dao.get_task_by_id(db, session=session, task_id=candidate.task_id, session_repo_id=candidate.binding_id)
        scoped, workspace = await manager.workspaces.prepare_checkout(session, runtime, row, existing=True)
    task = replace(
        workspace.task, task_id=candidate.task_id, plan_id=candidate.plan_id,
        pull_request_id=candidate.pull_request_id, pr_number=candidate.pr_number,
        branch=candidate.branch, base_ref=candidate.base_ref, operation="repair", review_id=candidate.review_id,
        submission_id=candidate.submission_id, reviewed_sha=candidate.reviewed_sha, progress_sha=candidate.progress_sha,
    )
    # Approval risk snapshots are verified separately by the safety middleware.
    # A repair binding pins identity, not the historical content of the worktree.
    identity = task.checkpoint()
    if saved and any(saved.get(k) != identity[k] for k in (
        "session_id", "session_repo_id", "task_id", "plan_id", "branch", "base_ref", "review_id", "reviewed_sha",
    )):
        raise BindingError("TARGET_MISMATCH", "恢复时原任务或审查关联已变化。")
    version = await read_workspace_head(workspace.backend, task.repo_dir)
    if workspace.task.session_repo_id != candidate.binding_id or version.head_ref != candidate.branch:
        raise BindingError("TARGET_MISMATCH", "原工作区仓库或当前分支不符，已保留现场。")
    task = replace(task, progress_sha=version.head_sha)
    async with database.session() as db:
        verified, payload = await _resolve(db, session, target, candidate.review_id, saved)
        if verified != candidate:
            raise BindingError("TARGET_MISMATCH", "核对工作区期间任务或审查关联已变化。")
    return scoped, workspace.with_task(task, payload)


async def capture_repair_progress(context, checkpoint):
    task = context.task
    version = await read_workspace_head(context.runtime.backend, task.repo_dir)
    if version.head_ref != task.branch:
        raise BindingError("TARGET_MISMATCH", "暂停前工作区已切换分支，无法续接原任务。")
    checkpoint["progress_sha"] = version.head_sha
    checkpoint.pop("progress_revision", None)  # Old content fingerprints are not binding constraints.
