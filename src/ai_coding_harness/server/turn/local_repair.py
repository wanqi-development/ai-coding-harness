"""Reopen a completed plan's reviewed checkout without restarting its scheduler."""

import re
from dataclasses import dataclass, replace

from sqlalchemy import func, select

from ai_coding_harness.agent.target_scope import BindingError
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import (
    Plan,
    PlanCheckout,
    PullRequest,
    Review,
    TaskSubmission,
    TaskSubmissionDelivery,
    WorkTask,
)
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.review import current_code_version


@dataclass(frozen=True)
class RepairCandidate:
    task_id: int
    plan_id: int
    binding_id: int
    review_id: int
    submission_id: int
    branch: str
    base_ref: str
    base_sha: str
    reviewed_sha: str
    revision: str
    progress_sha: str


def _authorized_review(message: str, requested: int | None) -> int | None:
    action = r"(?:修复|修正|整改|解决|改掉|改一下|\b(?:fix|repair|address)\b)"
    if not re.search(action, message, re.IGNORECASE) or re.search(
        rf"(?:不要|不用|无需|不必|先不|别|禁止|暂缓|not|don't)\s*{action}|"
        r"只(?:看|读|分析|解释)|如何|怎么|是否|能否|为什么|可以吗|不修改|\b(?:explain|how)\b", message, re.IGNORECASE,
    ):
        raise BindingError("REPAIR_NOT_AUTHORIZED", "请用户明确授权修复本地审查，询问或查看请使用 verify。")
    ids = {int(n) for n in re.findall(r"(?:审查|review)\s*[#＃]\s*(\d+)", message, re.IGNORECASE)}
    if len(ids) > 1 or (ids and requested and requested not in ids):
        raise BindingError("TARGET_MISMATCH", "用户指定的审查编号与目标不一致。")
    return requested or next(iter(ids), None)


async def _resolve(db, session, target, review_id, saved):
    # Resolve against persisted evidence first. A model-supplied task ID must not
    # disambiguate a historical review with identical commits in two repositories.
    query = select(Review).where(
        Review.session_id == session.db_id, Review.stage == "local", Review.status == "completed",
        Review.pull_request_id.is_(None), Review.plan_id.is_not(None),
    )
    if review_id is not None:
        query = query.where(Review.id == review_id)
    else:
        if target.task_id is not None:
            task = await dao.get_task_by_id(db, session=session, task_id=target.task_id)
            if not task or not task.plan_id:
                raise BindingError("TARGET_MISMATCH", "请核对原方案任务。")
            query = query.where(Review.plan_id == task.plan_id, Review.head_sha == task.latest_commit_sha)
        elif target.plan_id is not None:
            query = query.where(Review.plan_id == target.plan_id)
    reviews = list(await db.scalars(query.order_by(Review.id.desc()).limit(2)))
    if len(reviews) != 1:
        raise BindingError("REVIEW_TARGET_AMBIGUOUS", f"请核对已完成的本地审查编号，候选为 {[r.id for r in reviews]}。")
    review = reviews[0]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", review.head_sha):
        raise BindingError("HEAD_CHANGED", "缺少本地审查完整提交标识，请重新审查。")
    plan = await db.get(Plan, review.plan_id, with_for_update=True)
    if not plan or plan.session_id != session.db_id or plan.status != "done":
        raise BindingError("PLAN_NOT_DONE", "repair 仅适用于本会话中已完成的方案。")
    linked = set(await db.scalars(select(TaskSubmissionDelivery.submission_id).where(
        TaskSubmissionDelivery.review_id == review.id,
    )))
    if review.submission_id is not None:
        linked.add(review.submission_id)
    if len(linked) > 1:
        raise BindingError("REVIEW_TARGET_AMBIGUOUS", "审查关联存在冲突，请重新审查。")
    candidates = select(WorkTask, TaskSubmission).join(
        TaskSubmission, TaskSubmission.task_id == WorkTask.id
    ).where(
        WorkTask.session_id == session.db_id, WorkTask.user_id == session.user_id,
        WorkTask.plan_id == plan.id, TaskSubmission.commit_sha == review.head_sha,
    )
    if linked:
        candidates = candidates.where(TaskSubmission.id.in_(linked))
    rows = (await db.execute(candidates.limit(2).with_for_update())).all()
    if len(rows) != 1:
        raise BindingError("REVIEW_TARGET_AMBIGUOUS", "审查无法唯一关联原提交，不能猜测仓库或另建任务。")
    task, submission = rows[0]
    if (task.status != "active" or task.pull_request_id is not None
            or task.session_repo_id not in session.repositories
            or target.task_id not in (None, task.id) or target.plan_id not in (None, plan.id)
            or target.session_repo_id not in (None, task.session_repo_id)
            or (submission.branch, submission.base_ref) != (task.branch, task.base_ref)):
        raise BindingError("TARGET_MISMATCH", "请核对原任务、方案、仓库及分支，远程 PR 请走 PR 修复。")
    if await db.scalar(select(PullRequest.id).where(
        PullRequest.platform == task.git_platform, func.lower(PullRequest.repo_owner) == task.owner.lower(),
        func.lower(PullRequest.repo_name) == task.repo.lower(), PullRequest.state == "open",
        PullRequest.head_ref == task.branch,
    )):
        raise BindingError("OPEN_PR", "该分支已有开放 PR，请按 PR 续接。")
    checkout = await db.get(PlanCheckout, (plan.id, task.session_repo_id))
    if not checkout or (checkout.base_ref, checkout.base_commit) != (task.base_ref, review.base_sha):
        raise BindingError("CHECKOUT_MISSING", "原方案工作区不存在或审查基线已变化，请重新核对。")
    progress = saved.get("progress_sha") if saved else review.head_sha
    submissions = await dao.submissions_for(db, task.id)
    if (not progress or task.latest_commit_sha != progress or task.latest_head_sha != progress
            or not submissions or submissions[-1].commit_sha != progress):
        raise BindingError("HEAD_CHANGED", "候选提交已变化，请审查最新版本。")
    candidate = RepairCandidate(
        task.id, plan.id, task.session_repo_id, review.id, submission.id, task.branch, task.base_ref,
        checkout.base_commit, review.head_sha, review.code_revision, progress,
    )
    return candidate, dao.work_task_payload(task, submissions)


async def bind_local_repair(manager, database, session, runtime, target, user_message, saved):
    review_id = target.review_id if saved else _authorized_review(user_message, target.review_id)
    async with database.session() as db:
        candidate, _ = await _resolve(db, session, target, review_id, saved)
    if isinstance(runtime, Workspace):
        if runtime.task.operation != "repair" or runtime.task.review_id != candidate.review_id:
            raise BindingError("TARGET_MISMATCH", "本轮已有工作区，不能切换审查目标。")
        return session, runtime
    scoped, workspace = await manager.workspaces.prepare_plan(
        session, runtime, candidate.plan_id, expected_binding=candidate.binding_id, delivery_only=True,
    )
    task = replace(
        workspace.task, task_id=candidate.task_id, operation="repair", review_id=candidate.review_id,
        submission_id=candidate.submission_id, reviewed_sha=candidate.reviewed_sha, progress_sha=candidate.progress_sha,
    )
    if saved and any(saved.get(k) != v for k, v in task.checkpoint().items()):
        raise BindingError("TARGET_MISMATCH", "恢复时原任务或审查关联已变化。")
    version = await current_code_version(workspace.backend, task.repo_dir, base_ref=candidate.base_ref)
    progress_revision = saved.get("progress_revision") if saved else None
    if (task.session_repo_id != candidate.binding_id or task.plan_id != candidate.plan_id
            or task.branch != candidate.branch or task.base_ref != candidate.base_ref
            or version.head_ref != candidate.branch or version.base_sha != candidate.base_sha
            or version.head_sha != candidate.progress_sha
            or (version.dirty and not progress_revision)
            or version.code_revision != (progress_revision or candidate.revision)):
        raise BindingError("HEAD_CHANGED", "原分支、基线、HEAD 或工作区内容已变化，保留现场，请重新核对。")
    async with database.session() as db:
        verified, payload = await _resolve(db, session, target, candidate.review_id, saved)
        if verified != candidate:
            raise BindingError("HEAD_CHANGED", "核对工作区期间审查目标已变化。")
    return scoped, workspace.with_task(task, payload)


async def capture_repair_progress(context, checkpoint):
    task = context.task
    version = await current_code_version(context.runtime.backend, task.repo_dir, base_ref=task.base_ref)
    if version.head_sha != task.progress_sha or version.head_ref != task.branch:
        raise BindingError("HEAD_CHANGED", "暂停前修复工作区已偏离登记提交，无法自动恢复。")
    checkpoint["progress_revision"] = version.code_revision
