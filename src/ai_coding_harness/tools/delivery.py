"""Prepare immutable delivery candidates and enforce review and PR authorization."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from uuid import uuid4

from deepagents.backends.protocol import BackendProtocol
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.core.delivery_policy import (
    DeliveryPreference,
    DeliveryRequest,
    matching_preference,
)
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import Review, TaskSubmission, TaskSubmissionDelivery

_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
REVIEW_SNAPSHOT_PREFIX = "/tmp/aih-pr-review-"


class DeliveryError(RuntimeError):
    """A candidate or authorization could not be verified."""


@dataclass(frozen=True)
class DeliveryContext:
    database: Database
    scope: dao.WorkTaskScope
    backend: BackendProtocol
    repo_dir: str
    repo_url: str


@dataclass(frozen=True)
class GitCandidate:
    base_sha: str
    code_digest: str
    kind: str


@dataclass(frozen=True)
class DeliveryCandidate:
    submission_id: int
    task_id: int
    commit_sha: str
    branch: str
    base_ref: str
    git: GitCandidate
    review_id: int | None
    needs_review: bool
    waiver: str
    review_dir: str = ""

    def review_target(self) -> dict[str, int | str]:
        return {
            "submission_id": self.submission_id,
            "base_sha": self.git.base_sha,
            "head_sha": self.commit_sha,
            "review_dir": self.review_dir,
        }


@dataclass
class DeliveryTurn:
    request: DeliveryRequest
    preferences: tuple[DeliveryPreference, ...]
    initial_task_id: int | None
    initial_sha: str
    candidate: DeliveryCandidate | None = None
    submitted_id: int | None = None
    review_snapshot_dirs: set[str] = field(default_factory=set)


async def lock_delivery_scope(db: AsyncSession, scope: dao.WorkTaskScope) -> None:
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(text("BEGIN IMMEDIATE"))
    else:
        await dao.lock_repo(
            db, user_id=scope.user_id, platform=scope.git_platform,
            owner=scope.owner, name=scope.repo,
        )


async def _git(ctx: DeliveryContext, command: str, *, directory: str = "") -> str:
    root = shlex.quote(directory or ctx.repo_dir)
    response = await ctx.backend.aexecute(f"git -C {root} {command}", timeout=40)
    if response.exit_code != 0:
        raise DeliveryError("无法核对 Git 候选版本，请检查工作区与远端后重试。")
    return response.output


def _document(path: str) -> bool:
    file = PurePosixPath(path.casefold())
    if file.name in {"agents.md", "skill.md", "claude.md"} or any(
        part.startswith(".") for part in file.parts
    ):
        return False
    return file.suffix in {".md", ".markdown", ".rst", ".adoc"} or (
        file.name in {"readme", "license", "changelog"}
        or (file.suffix == ".txt" and "docs" in file.parts)
    )


def summarize_diff(base_sha: str, raw: str) -> GitCandidate:
    """Classify Git's NUL-delimited change list and fingerprint its code portion."""
    parts = raw.removesuffix("\0").split("\0") if raw else []
    if len(parts) % 2 or any(not item.startswith(":") for item in parts[::2]):
        raise DeliveryError("候选版本的 Git diff 不完整，请重试。")
    code = [
        (metadata, path)
        for metadata, path in zip(parts[::2], parts[1::2], strict=True)
        if not _document(path) or {"160000", "120000"}.intersection(
            metadata.removeprefix(":").split(" ", 2)[:2]
        )
    ]
    kind = "code" if code else "docs" if parts else "empty"
    digest = hashlib.sha256(repr(sorted(code)).encode()).hexdigest()
    return GitCandidate(base_sha, digest, kind)


async def inspect_candidate(ctx: DeliveryContext, base_ref: str, commit_sha: str) -> GitCandidate:
    if _OID.fullmatch(commit_sha) is None or not base_ref:
        raise DeliveryError("候选提交 SHA 或目标分支不可用。")
    try:
        base = await _git(ctx, f"rev-parse --verify {shlex.quote(f'refs/remotes/origin/{base_ref}^{{commit}}')}")
    except DeliveryError:
        base = await _git(ctx, f"rev-parse --verify {shlex.quote(f'refs/heads/{base_ref}^{{commit}}')}")
    base = base.strip()
    if _OID.fullmatch(base) is None:
        raise DeliveryError("无法读取目标分支的提交版本。")
    return await _inspect_diff(ctx, base, commit_sha)


async def _inspect_diff(
    ctx: DeliveryContext, base: str, commit_sha: str, *, directory: str = "",
) -> GitCandidate:
    merge_base = (await _git(ctx, f"merge-base {base} {commit_sha}", directory=directory)).strip()
    if _OID.fullmatch(merge_base) is None:
        raise DeliveryError("无法确定候选提交的比较基准。")
    raw = await _git(
        ctx, f"diff --raw --no-abbrev --no-renames --no-ext-diff -z {merge_base} {commit_sha} --",
        directory=directory,
    )
    return summarize_diff(merge_base, raw)


async def _snapshot_candidate(
    ctx: DeliveryContext, turn: DeliveryTurn, base: str, head: str,
) -> str:
    if _OID.fullmatch(base) is None or _OID.fullmatch(head) is None:
        raise DeliveryError("候选提交的 Git 快照缺少可验证的 SHA。")
    directory = REVIEW_SNAPSHOT_PREFIX + uuid4().hex
    turn.review_snapshot_dirs.add(directory)
    command = (
        f"git init --quiet --bare {directory} && git -C {directory} fetch --quiet "
        f"--no-tags --no-write-fetch-head --no-recurse-submodules {shlex.quote(ctx.repo_url)} "
        f"{base} {head}"
    )
    result = await ctx.backend.aexecute(command, timeout=120)
    if result.exit_code != 0:
        raise DeliveryError("无法获取候选版本的精确 Git 快照，请检查仓库连接。")
    return directory


async def prepare_delivery(
    db: AsyncSession,
    submission: TaskSubmission,
    facts: GitCandidate,
    turn: DeliveryTurn,
) -> DeliveryCandidate:
    row = await db.get(TaskSubmissionDelivery, submission.id)
    if row is None:
        row = TaskSubmissionDelivery(
            submission_id=submission.id, base_sha=facts.base_sha,
            code_digest=facts.code_digest, change_kind=facts.kind,
        )
        db.add(row)
    elif row.base_sha and (
        row.base_sha != facts.base_sha or row.code_digest != facts.code_digest
    ):
        row.review_id = None
        row.accepted_by = None
        row.accepted_at = None
        row.pr_authorization = ""
    row.base_sha, row.code_digest, row.change_kind = facts.base_sha, facts.code_digest, facts.kind

    rule = matching_preference(turn.preferences, "review", facts.kind)
    waive = ""
    if turn.request.require_review is False or (
        turn.request.require_review is None and row.review_waiver == "user"
    ):
        waive = "user"
    elif turn.request.require_review is None and rule is not None and not rule.enabled:
        waive = "preference"
    elif turn.request.require_review is None and rule is None and facts.kind == "docs":
        waive = "docs"
    row.review_waiver = waive
    if row.review_id is not None:
        review = await db.get(Review, row.review_id)
        if review is None or review.status != "completed":
            row.review_id = None
    if row.review_id is None and not waive and facts.kind != "empty":
        row.review_id = await db.scalar(
            select(TaskSubmissionDelivery.review_id)
            .join(TaskSubmission, TaskSubmission.id == TaskSubmissionDelivery.submission_id)
            .join(Review, Review.id == TaskSubmissionDelivery.review_id)
            .where(
                TaskSubmission.task_id == submission.task_id,
                TaskSubmissionDelivery.submission_id != submission.id,
                TaskSubmissionDelivery.base_sha == facts.base_sha,
                TaskSubmissionDelivery.code_digest == facts.code_digest,
                Review.status == "completed",
            )
            .order_by(TaskSubmission.id.desc())
            .limit(1)
        )
    await db.flush()
    return DeliveryCandidate(
        submission.id, submission.task_id, submission.commit_sha, submission.branch,
        submission.base_ref, facts,
        row.review_id, facts.kind != "empty" and not waive and row.review_id is None, waive,
    )


async def record_acceptance(
    database: Database, scope: dao.WorkTaskScope, task_id: int, request: DeliveryRequest,
    latest_sha: str,
) -> None:
    async with database.session() as db:
        await lock_delivery_scope(db, scope)
        current = await dao.get_work_task(db, scope=scope, task_id=task_id)
        if current is None or not current[1] or current[1][-1].commit_sha != latest_sha:
            raise DeliveryError("候选版本已变化或不存在，请先核对最新提交。")
        submission = current[1][-1]
        if request.acceptance_sha and not submission.commit_sha.startswith(request.acceptance_sha):
            raise DeliveryError("你确认的 SHA 与当前候选版本不一致。")
        row = await db.get(TaskSubmissionDelivery, submission.id)
        if row is None:
            row = TaskSubmissionDelivery(
                submission_id=submission.id, base_sha="", code_digest="", change_kind="unknown",
            )
            db.add(row)
        row.accepted_by = scope.user_id
        row.accepted_at = datetime.now(UTC)


def authorization_source(
    turn: DeliveryTurn, kind: str, task_id: int, submission_id: int, commit_sha: str,
) -> str:
    if turn.request.create_pr is False:
        return ""
    if turn.request.create_pr is True:
        same_task = turn.initial_task_id in (None, task_id)
        same_candidate = (
            turn.submitted_id == submission_id
            if turn.request.after_changes
            else turn.initial_task_id == task_id and turn.initial_sha == commit_sha
        )
        return "user" if same_task and same_candidate else ""
    rule = matching_preference(turn.preferences, "create_pr", kind)
    return "preference" if rule is not None and rule.enabled and turn.submitted_id == submission_id else ""


async def _remote_sha(ctx: DeliveryContext, branch: str) -> str:
    ref = f"refs/heads/{branch}"
    response = await ctx.backend.aexecute(
        f"git ls-remote --exit-code --refs {shlex.quote(ctx.repo_url)} {shlex.quote(ref)}",
        timeout=40,
    )
    if response.exit_code != 0:
        raise DeliveryError("无法从远端核实任务分支的 head，请稍后重试。")
    words = response.output.strip().split()
    if len(words) != 2 or words[1] != ref or _OID.fullmatch(words[0]) is None:
        raise DeliveryError("远端没有返回可核对的任务分支版本。")
    return words[0]


async def verify_remote_head(ctx: DeliveryContext, branch: str, commit_sha: str) -> None:
    if await _remote_sha(ctx, branch) != commit_sha:
        raise DeliveryError("远端 head 已变化，请核对并验收最新提交后重试。")


async def authorized_delivery(
    ctx: DeliveryContext, turn: DeliveryTurn, submission: TaskSubmission,
) -> tuple[DeliveryCandidate, str]:
    if turn.request.create_pr is False or (
        turn.request.create_pr is None
        and not any(rule.action == "create_pr" and rule.enabled for rule in turn.preferences)
    ):
        raise DeliveryError("候选版本待验收。请在确认后明确要求创建 PR。")
    directory = ""
    async with ctx.database.session() as db:
        await lock_delivery_scope(db, ctx.scope)
        current = await dao.get_work_task(db, scope=ctx.scope, task_id=submission.task_id)
        if current is None or not current[1] or current[1][-1].id != submission.id:
            raise DeliveryError("任务的最新候选已变化，请核对后重新授权。")
        row = await db.get(TaskSubmissionDelivery, submission.id)
        if row is not None and row.base_sha:
            facts = GitCandidate(row.base_sha, row.code_digest, row.change_kind)
        else:
            try:
                facts = await inspect_candidate(ctx, submission.base_ref, submission.commit_sha)
            except DeliveryError:
                base = await _remote_sha(ctx, submission.base_ref)
                directory = await _snapshot_candidate(ctx, turn, base, submission.commit_sha)
                facts = await _inspect_diff(ctx, base, submission.commit_sha, directory=directory)
        source = authorization_source(
            turn, facts.kind, submission.task_id, submission.id, submission.commit_sha,
        )
        if not source:
            raise DeliveryError("当前提交没有匹配的创建授权，请确认目标版本后重新要求创建 PR。")
        candidate = await prepare_delivery(db, submission, facts, turn)
    if candidate.needs_review and not directory:
        try:
            await _git(ctx, f"merge-base {candidate.git.base_sha} {candidate.commit_sha}")
        except DeliveryError:
            directory = await _snapshot_candidate(
                ctx, turn, candidate.git.base_sha, candidate.commit_sha,
            )
    candidate = replace(candidate, review_dir=directory) if directory else candidate
    turn.candidate = candidate
    if candidate.git.kind == "empty":
        raise DeliveryError("候选提交相对目标分支没有可交付的改动。")
    if candidate.needs_review:
        raise DeliveryError(
            "当前候选版本需要先完成审查；审查完成后可继续创建 PR。\n"
            f"review_target: {json.dumps(candidate.review_target())}"
        )
    return candidate, source
