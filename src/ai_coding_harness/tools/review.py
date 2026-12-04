"""Independent, code-versioned reviews.

Findings are advisory. The delivery policy can require a saved review for a
specific candidate before PR creation.
"""

from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

import httpx
from deepagents.backends.protocol import BackendProtocol
from langchain_core.tools import BaseTool, tool
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ai_coding_harness.agent.turn_state import PrReviewTarget, TurnState
from ai_coding_harness.core.codeplatform import Platform
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import AgentSession, TaskSubmissionDelivery
from ai_coding_harness.server.pull_tracking import PullTracker
from ai_coding_harness.tools.context import get_configurable
from ai_coding_harness.tools.delivery import REVIEW_SNAPSHOT_PREFIX, lock_delivery_scope
from ai_coding_harness.tools.pr_client import PrClient, pull_state, pull_summary

SAVE_REVIEW_TOOL = "save_review"
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
_FULL_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class ReviewTargetError(RuntimeError):
    """The requested review target could not be resolved to readable commits."""


@dataclass(frozen=True)
class ReviewContext:
    database: Database
    session_id: int
    platform: str
    owner: str
    repo: str
    repo_dir: str
    backend: BackendProtocol
    plan_id: int | None = None
    pr_client: PrClient | None = None
    pull_tracker: PullTracker | None = None


@dataclass(frozen=True)
class CodeVersion:
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    code_revision: str
    dirty: bool


async def _exec(
    backend: BackendProtocol, command: str, *, timeout: int = 30
) -> tuple[str, int]:
    execute = getattr(backend, "aexecute", None)
    if not callable(execute):
        raise TypeError("当前后端不支持代码版本检查")
    response = await execute(command, timeout=timeout)
    output = str(getattr(response, "output", "") or "").strip()
    code = getattr(response, "exit_code", None)
    return output, int(code if code is not None else 0)


def _first_line(text: str) -> str:
    return text.splitlines()[0].strip() if text.strip() else ""


def _fetch_pr_snapshot(
    ctx: ReviewContext, directory: str, base_sha: str, head_sha: str, head: dict
) -> str:
    host = Platform(ctx.platform).host
    origin = f"https://{host}/{ctx.owner}/{ctx.repo}.git"
    fork = head.get("repo")
    source = fork.get("full_name") if isinstance(fork, dict) else None
    fork_url = (
        f"https://{host}/{source}.git"
        if isinstance(source, str)
        and _FULL_NAME.fullmatch(source)
        and not {".", ".."}.intersection(source.split("/"))
        else origin
    )
    git = f"git -C {shlex.quote(directory)}"
    fetch = f"{git} fetch --quiet --no-tags --no-write-fetch-head --no-recurse-submodules"
    return f"""set -eu
git init --quiet --bare {shlex.quote(directory)}
if ! {fetch} {shlex.quote(origin)} {base_sha} {head_sha}; then
    {fetch} {shlex.quote(origin)} {base_sha}
    {fetch} {shlex.quote(fork_url)} {head_sha}
fi
{git} merge-base {base_sha} {head_sha}
"""


async def _register_review_pr(
    ctx: ReviewContext, number: int, pull: dict, base_ref: str, head_ref: str, head_sha: str
) -> int:
    if ctx.pull_tracker is not None:
        return (await ctx.pull_tracker.record(pull)).id
    key = {"platform": ctx.platform, "owner": ctx.owner, "repo": ctx.repo, "number": number}
    async with ctx.database.session() as db:
        row = await dao.get_pull_request(db, **key)
        if row is None:
            summary = pull_summary(pull)
            try:
                async with db.begin_nested():
                    row = await dao.upsert_pull_request(
                        db, **key, title=summary["title"], url=summary["url"],
                        author=summary["author"], state=pull_state(pull),
                        base_ref=base_ref, head_ref=head_ref, head_sha=head_sha,
                    )
            except IntegrityError:
                row = await dao.get_pull_request(db, **key)
                if row is None:
                    raise
        return row.id


async def cleanup_pr_review_snapshots(
    backend: BackendProtocol, state: TurnState
) -> None:
    paths = [
        shlex.quote(path) for path in state.review_snapshot_dirs
        if path.startswith(REVIEW_SNAPSHOT_PREFIX)
        and re.fullmatch(r"[0-9a-f]{32}", path.removeprefix(REVIEW_SNAPSHOT_PREFIX))
    ]
    if paths:
        _, code = await _exec(backend, "rm -rf -- " + " ".join(paths))
        if code:
            raise RuntimeError("清理 PR 审查快照失败")


async def _prepare_review_target(
    ctx: ReviewContext, state: TurnState, number: int, client: PrClient
) -> PrReviewTarget:
    try:
        pull = await client.get_pull(owner=ctx.owner, repo=ctx.repo, number=number)
    except httpx.HTTPError:
        raise ReviewTargetError(f"无法读取 PR #{number}，请检查仓库权限和代码平台连接。") from None
    if "error" in pull:
        raise ReviewTargetError(f"无法读取 PR #{number}，请检查仓库权限和代码平台连接。")
    base, head = pull.get("base"), pull.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        raise ReviewTargetError(f"PR #{number} 的平台快照缺少 base/head，无法开始审查。")
    base_sha, head_sha = str(base.get("sha") or ""), str(head.get("sha") or "")
    if not _COMMIT_SHA.fullmatch(base_sha) or not _COMMIT_SHA.fullmatch(head_sha):
        raise ReviewTargetError(f"PR #{number} 的平台快照缺少有效的 commit SHA。")
    directory = REVIEW_SNAPSHOT_PREFIX + uuid4().hex
    state.review_snapshot_dirs.add(directory)
    command = _fetch_pr_snapshot(ctx, directory, base_sha, head_sha, head)
    _, code = await _exec(ctx.backend, command, timeout=120)
    if code:
        raise ReviewTargetError(f"PR #{number} 的精确提交无法读取，审查未开始。")
    base_ref, head_ref = str(base.get("ref") or base_sha), str(head.get("ref") or head_sha)
    pull_id = await _register_review_pr(ctx, number, pull, base_ref, head_ref, head_sha)
    return PrReviewTarget(pull_id, base_ref, base_sha, head_ref, head_sha, directory)


async def current_code_version(
    backend: BackendProtocol,
    repo_dir: str,
    *,
    base_ref: str = "",
    head_ref: str = "",
) -> CodeVersion:
    """Compute a revision that survives the local-edit → commit transition.

    The canonical fingerprint is ``base_sha + diff(base_sha..worktree)`` plus
    untracked file hashes. A local review therefore remains valid after those
    same edits are committed, but becomes stale as soon as content changes.
    """
    root = shlex.quote(repo_dir.rstrip("/"))
    requested_base = base_ref.strip()
    if requested_base:
        base_cmd = (
            f"git -C {root} rev-parse --verify {shlex.quote('origin/' + requested_base)} "
            f"2>/dev/null || git -C {root} rev-parse --verify {shlex.quote(requested_base)}"
        )
        base_out, code = await _exec(backend, base_cmd)
        if code != 0 or not base_out:
            base_cmd = f"git -C {root} rev-parse --verify HEAD"
            base_out, code = await _exec(backend, base_cmd)
    else:
        base_cmd = (
            f"git -C {root} symbolic-ref --quiet --short refs/remotes/origin/HEAD "
            "2>/dev/null | sed 's#^origin/##'"
        )
        base_name, _ = await _exec(backend, base_cmd)
        requested_base = _first_line(base_name) or "master"
        base_cmd = (
            f"git -C {root} rev-parse --verify {shlex.quote('origin/' + requested_base)} "
            f"2>/dev/null || git -C {root} rev-parse --verify {shlex.quote(requested_base)}"
        )
        base_out, code = await _exec(backend, base_cmd)
        if code != 0 or not base_out:
            base_cmd = f"git -C {root} rev-parse --verify HEAD"
            base_out, code = await _exec(backend, base_cmd)
    if code != 0 or not base_out:
        raise ValueError("无法解析目标分支 SHA")
    base_sha = _first_line(base_out)

    head_out, head_code = await _exec(backend, f"git -C {root} rev-parse HEAD")
    if head_code != 0 or not head_out:
        raise ValueError("无法解析当前 HEAD SHA")
    head_sha = _first_line(head_out)

    diff_cmd = (
        f"git -C {root} diff --binary {shlex.quote(base_sha)} -- . | sha256sum"
    )
    diff_out, diff_code = await _exec(backend, diff_cmd)
    if diff_code != 0:
        raise ValueError("无法计算工作区差异指纹")
    diff_hash = _first_line(diff_out).split()[0] if diff_out else ""

    untracked_cmd = (
        f"cd {root} && "
        "git ls-files --others --exclude-standard -z | sort -z | "
        "xargs -0 -r sha256sum | sort | sha256sum"
    )
    untracked_out, untracked_code = await _exec(backend, untracked_cmd)
    if untracked_code != 0:
        raise ValueError("无法计算未跟踪文件指纹")
    untracked_hash = (
        _first_line(untracked_out).split()[0] if untracked_out else ""
    )

    status_out, status_code = await _exec(
        backend, f"git -C {root} status --porcelain"
    )
    if status_code != 0:
        raise ValueError("无法读取 Git 工作区状态")
    revision = hashlib.sha256(
        f"{base_sha}\n{diff_hash}\n{untracked_hash}".encode()
    ).hexdigest()
    current_head_ref, _ = await _exec(
        backend, f"git -C {root} branch --show-current"
    )
    return CodeVersion(
        base_ref=requested_base,
        base_sha=base_sha,
        head_ref=head_ref.strip() or _first_line(current_head_ref),
        head_sha=head_sha,
        code_revision=revision,
        dirty=bool(status_out.strip()),
    )


def _review_summary(
    findings: list[dict[str, Any]],
    *,
    stage: str = "local",
) -> tuple[str, dict[str, int], str]:
    counts = {level: 0 for level in ("P0", "P1", "P2", "P3")}
    for finding in findings:
        counts[finding["severity"]] += 1
    summary = (
        f"P0={counts['P0']} / P1={counts['P1']} / "
        f"P2={counts['P2']} / P3={counts['P3']}"
    )
    if stage == "pr":
        reminder = "PR 审查完成。下一步请检查结论并合并 PR；合并后本阶段任务完成。"
    else:
        reminder = (
            "本地审查完成。下一步由主控按当前任务目标决定继续修改或交付 PR；"
            "创建并合并 PR 后本阶段任务完成。"
        )
    return summary, counts, reminder


def build_review_tools(ctx: ReviewContext) -> list[BaseTool]:
    @tool
    async def prepare_pr_review(number: int) -> str:
        """固定本会话仓库中指定 PR 的 base/head SHA，并准备只读 Git 对象快照。

        PR 审查开始时调用。用返回的 git -C 路径读取指定提交，审查后以同一 PR 编号保存。
        """
        state = get_configurable("turn_state")
        if number <= 0 or ctx.pr_client is None or not isinstance(state, TurnState):
            return "无法准备 PR 审查：请在审查轮传入有效的 PR 编号。"
        async with state.pr_review_lock:
            target = state.review_targets.get(number)
            if target is None:
                try:
                    target = await _prepare_review_target(ctx, state, number, ctx.pr_client)
                except ReviewTargetError as exc:
                    return str(exc)
                state.review_targets[number] = target
        git = f"git -C {target.snapshot_dir}"
        return (
            f"PR #{number} 已固定为 {target.base_sha}...{target.head_sha}。\n"
            f"文件清单：{git} diff --name-status {target.base_sha}...{target.head_sha}\n"
            f"差异：{git} diff {target.base_sha}...{target.head_sha} -- <文件路径>\n"
            f"源码：{git} show {target.head_sha}:<文件路径>\n"
            f"保存时传 stage=pr、pull_request_number={number}。"
        )

    @tool
    async def save_review(
        report_markdown: str,
        findings: list[dict],
        base_ref: str = "",
        summary: str = "",
        stage: str = "local",
        pull_request_id: int | None = None,
        pull_request_number: int | None = None,
        head_ref: str = "",
        provider: str = "",
        model_name: str = "",
        submission_id: int | None = None,
    ) -> str:
        """Persist a code review bound to the exact current code revision.

        Pass the submission_id from review_target when reviewing a registered
        candidate (stage=local). Omit it for a worktree or final PR review.
        Do not report a review as complete until the report and findings are ready.
        """
        if stage not in {"local", "pr"}:
            return "审查未保存：stage 必须是 local 或 pr。"
        state = get_configurable("turn_state")
        turn = state.delivery if isinstance(state, TurnState) else None
        candidate = None
        if submission_id is not None:
            if stage != "local" or pull_request_id is not None or pull_request_number is not None:
                return "审查未保存：submission_id 仅适用于本地候选审查。"
            candidate = turn.candidate if turn is not None else None
            if candidate is None or candidate.submission_id != submission_id:
                return "审查未保存：submission_id 与本轮候选版本不一致。"
        target = None
        if stage == "local" and ctx.pr_client is not None and (
            pull_request_id is not None or pull_request_number is not None
        ):
            return "审查未保存：指定 PR 时请按 stage=pr 和对应 PR 编号保存。"
        if stage == "pr" and ctx.pr_client is not None:
            target = (
                state.review_targets.get(pull_request_number)
                if isinstance(state, TurnState) and pull_request_number is not None
                else None
            )
            if target is None:
                return "审查未保存：请先为同一个 PR 编号准备快照。"
            if pull_request_id is not None and pull_request_id != target.pull_request_id:
                return "审查未保存：PR 编号与审查快照不一致。"
            pull_request_id = target.pull_request_id
        if stage == "pr" and pull_request_id is None:
            if pull_request_number is None:
                return (
                    "审查未保存：PR 阶段审查必须提供 pull_request_id "
                    "或 pull_request_number。"
                )
            async with ctx.database.session() as db:
                pull = await dao.get_pull_request(
                    db,
                    platform=ctx.platform,
                    owner=ctx.owner,
                    repo=ctx.repo,
                    number=int(pull_request_number),
                )
            if pull is None:
                return (
                    f"审查未保存：本地 PR 表没有 #{pull_request_number}，"
                    "请先刷新 PR 状态。"
                )
            pull_request_id = pull.id
        if not report_markdown.strip():
            return "审查未保存：report_markdown 不能为空。"
        plan_id = state.plan_id if isinstance(state, TurnState) else ctx.plan_id
        try:
            if candidate is not None:
                version = CodeVersion(
                    candidate.base_ref, candidate.git.base_sha, candidate.branch,
                    candidate.commit_sha, candidate.git.code_digest, dirty=False,
                )
            elif target is None:
                version = await current_code_version(
                    ctx.backend, ctx.repo_dir, base_ref=base_ref, head_ref=head_ref,
                )
            else:
                version = CodeVersion(
                    target.base_ref, target.base_sha, target.head_ref, target.head_sha,
                    hashlib.sha256(f"{target.base_sha}\n{target.head_sha}".encode()).hexdigest(),
                    dirty=False,
                )
            async with ctx.database.session() as db:
                delivery = None
                if candidate is not None:
                    user_id = await db.scalar(
                        select(AgentSession.user_id).where(AgentSession.id == ctx.session_id)
                    )
                    if user_id is None:
                        return "审查未保存：本会话没有绑定用户，无法关联候选版本。"
                    scope = dao.WorkTaskScope(user_id, ctx.platform, ctx.owner, ctx.repo)
                    await lock_delivery_scope(db, scope)
                    task = await dao.get_work_task(db, scope=scope, task_id=candidate.task_id)
                    submission = task[1][-1] if task is not None and task[1] else None
                    delivery = await db.get(TaskSubmissionDelivery, candidate.submission_id)
                    if (
                        submission is None
                        or submission.id != candidate.submission_id
                        or submission.commit_sha != candidate.commit_sha
                        or delivery is None
                        or delivery.base_sha != candidate.git.base_sha
                        or delivery.code_digest != candidate.git.code_digest
                    ):
                        return "审查未保存：待审查候选版本已变化，请重新读取提交。"
                review, items = await dao.store_review(
                    db,
                    session_id=ctx.session_id,
                    plan_id=plan_id,
                    pull_request_id=pull_request_id,
                    stage=stage,
                    base_ref=version.base_ref,
                    base_sha=version.base_sha,
                    head_ref=version.head_ref,
                    head_sha=version.head_sha,
                    code_revision=version.code_revision,
                    summary=summary.strip(),
                    report_markdown=report_markdown,
                    findings=findings,
                    reviewer_agent="reviewer",
                    provider=provider,
                    model_name=model_name,
                    scope_to_target=ctx.pr_client is not None or candidate is not None,
                    next_action=(
                        "审查结论已保存。需要修改代码时，请由用户确认修复范围。"
                        if ctx.pr_client is not None or candidate is not None
                        else None
                    ),
                )
                payload = dao.review_payload(review, items)
                if delivery is not None:
                    delivery.review_id = review.id
        except (TypeError, ValueError) as exc:
            return f"审查未保存：{exc}"
        if isinstance(state, TurnState):
            state.review_id = review.id
            state.review_payload = payload
        if candidate is not None and turn is not None and turn.candidate == candidate:
            turn.candidate = replace(candidate, review_id=review.id, needs_review=False)
        text, _, reminder = _review_summary(
            [
                {"severity": item.severity, "status": item.status}
                for item in items
            ],
            stage=stage,
        )
        if ctx.pr_client is not None or candidate is not None:
            reminder = ""
        return (
            f"审查已保存：review_id={review.id}，{text}，"
            f"代码版本 {version.code_revision[:12]}。{reminder}"
        )

    @tool
    async def latestReview() -> str:
        """Read the latest persisted review summary for this session."""
        async with ctx.database.session() as db:
            latest = await dao.latest_review(db, session_id=ctx.session_id)
        if latest is None:
            return "本会话还没有审查记录。"
        review, findings = latest
        summary, _, reminder = _review_summary(
            [
                {"severity": item.severity, "status": item.status}
                for item in findings
            ],
            stage=review.stage,
        )
        return (
            f"review_id={review.id} stage={review.stage} status={review.status} "
            f"{summary}；{reminder}\n{review.report_markdown}"
        )

    tools = [save_review, latestReview]
    if ctx.pr_client is not None:
        tools.append(prepare_pr_review)
    return tools


__all__ = [
    "CodeVersion",
    "ReviewContext",
    "build_review_tools",
    "current_code_version",
]
