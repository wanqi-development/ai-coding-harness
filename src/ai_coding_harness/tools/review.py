"""Independent, code-versioned reviews.

Findings are advisory.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

import httpx
from deepagents.backends.protocol import BackendProtocol
from langchain_core.tools import BaseTool, tool
from pydantic import ConfigDict, Field
from sqlalchemy import select

from ai_coding_harness.agent.pr_state import PrReviewTarget, PrState
from ai_coding_harness.agent.turn_context import (
    TurnContext,
    current_plan,
    current_pr,
    current_task,
    current_turn,
)
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.core.tool_errors import invalid_arguments, tool_error
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import TaskSubmission
from ai_coding_harness.server.pull_tracking import PullTracker
from ai_coding_harness.tools.pr_client import PrClient, PrLookupError
from ai_coding_harness.tools.repository_args import RepositoryArgs

SAVE_REVIEW_TOOL = "save_review"
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
_FULL_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class ReviewTargetError(RuntimeError):
    """The requested review target could not be resolved to readable commits."""


REVIEW_SNAPSHOT_PREFIX = "/tmp/aih-pr-review-"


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
    dynamic: bool = False
    settings: Settings | None = None
    user_id: int | None = None
    coding: bool = False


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


async def cleanup_pr_review_snapshots(
    backend: BackendProtocol, state: PrState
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
    ctx: ReviewContext, state: PrState, number: int, client: PrClient
) -> PrReviewTarget:
    try:
        tracker = ctx.pull_tracker or PullTracker(
            ctx.settings, ctx.database, RepoSpec(owner=ctx.owner, repo=ctx.repo, platform=Platform(ctx.platform)),
            ctx.session_id, client,
        )
        pull, tracked = await tracker.lookup(number)
    except (httpx.HTTPError, PrLookupError):
        raise ReviewTargetError(f"无法读取 PR #{number}。") from None
    if "error" in pull:
        raise ReviewTargetError(f"无法读取 PR #{number}。")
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
    pull_id = tracked.id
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


class GetReviewArgs(RepositoryArgs):
    review_id: int | None = Field(None, gt=0, strict=True, description="审查报告编号。省略时查询本会话指定范围内最近一份。")


class PrepareReviewArgs(RepositoryArgs):
    number: int = Field(gt=0, description="目标仓库的 PR 编号。")


class SaveReviewArgs(RepositoryArgs):
    model_config = ConfigDict(extra="forbid")
    report_markdown: str = Field(description="完整审查报告。")
    findings: list[dict] = Field(description="结构化审查发现。")
    base_ref: str = Field("", description="审查基准分支。")
    summary: str = Field("", description="审查摘要。")
    stage: str = Field("local", description="审查类型 local 或 pr。")
    pull_request_number: int | None = Field(None, gt=0, description="仓库内 PR 编号。")
    head_ref: str = Field("", description="审查源分支。")
    provider: str = Field("", description="模型提供方。")
    model_name: str = Field("", description="审查模型名称。")


def build_review_tools(ctx: ReviewContext) -> list[BaseTool]:
    def active_context() -> ReviewContext | None:
        turn = current_turn()
        if ctx.dynamic:
            if turn is None:
                return None
            if (not isinstance(turn, TurnContext) or turn.session.db_id != ctx.session_id
                    or turn.workspace is None or turn.session.repo is None
                    or (ctx.user_id is not None and turn.session.user_id != ctx.user_id)):
                return None
            repo = turn.session.repo
            from ai_coding_harness.tools.git import build_git_client

            client = build_git_client(ctx.settings, repo) if ctx.settings is not None else None
            tracker = PullTracker(
                ctx.settings, ctx.database, repo, turn.session.db_id, client,
                runtime=turn.runtime, repo_url=f"{repo.web_url}.git", repo_dir=turn.task.repo_dir,
            ) if ctx.settings is not None and client is not None else None
            return replace(
                ctx, session_id=turn.session.db_id, platform=repo.platform.value,
                owner=repo.owner, repo=repo.repo, repo_dir=turn.task.repo_dir,
                backend=turn.runtime.backend, plan_id=turn.task.plan_id,
                pr_client=client,
                pull_tracker=tracker, dynamic=False,
            )
        if isinstance(turn, TurnContext) and turn.session.db_id != ctx.session_id:
            return None
        return ctx

    @tool(args_schema=PrepareReviewArgs)
    async def prepare_pr_review(number: int, session_repo_id: int | None = None) -> str:
        """固定本会话仓库中指定 PR 的 base/head SHA，并准备只读 Git 对象快照。

        PR 审查开始时调用。用返回的 git -C 路径读取指定提交，审查后以同一 PR 编号保存。
        """
        active = active_context()
        state = current_pr()
        if active is None or number <= 0 or active.pr_client is None or state is None:
            return tool_error("REVIEW_TARGET_REQUIRED", "无法准备 PR 审查：缺少有效的审查上下文或 PR 编号。")
        binding = current_turn().session.target_binding
        if binding is None or session_repo_id not in (None, binding.id):
            return tool_error("REPOSITORY_MISMATCH", "审查与目标仓库不一致。")
        key = binding.repository_id, number
        async with state.review_lock:
            target = state.review_targets.get(key)
            if target is None:
                try:
                    target = await _prepare_review_target(active, state, number, active.pr_client)
                except ReviewTargetError as exc:
                    return tool_error("REVIEW_TARGET_REQUIRED", str(exc))
                state.review_targets[key] = target
        git = f"git -C {target.snapshot_dir}"
        return (
            f"PR #{number} 已固定为 {target.base_sha}...{target.head_sha}。\n"
            f"文件清单：{git} diff --name-status {target.base_sha}...{target.head_sha}\n"
            f"差异：{git} diff {target.base_sha}...{target.head_sha} -- <文件路径>\n"
            f"源码：{git} show {target.head_sha}:<文件路径>\n"
            f"保存时传 stage=pr、pull_request_number={number}。"
        )

    @tool(args_schema=SaveReviewArgs)
    async def save_review(
        report_markdown: str,
        findings: list[dict],
        base_ref: str = "",
        summary: str = "",
        stage: str = "local",
        pull_request_number: int | None = None,
        head_ref: str = "",
        provider: str = "",
        model_name: str = "",
        session_repo_id: int | None = None,
    ) -> str:
        """Persist a code review bound to the exact current code revision.

        Do not report a review as complete until the report and findings are ready.
        """
        if stage not in {"local", "pr"}:
            return tool_error("REVIEW_SAVE_FAILED", "审查未保存：stage 必须是 local 或 pr。")
        active = active_context()
        if active is None:
            return tool_error("REVIEW_SAVE_FAILED", "审查未保存：当前轮次没有匹配的工作区。")
        state = current_pr()
        target = None
        turn = current_turn()
        binding = getattr(turn.session, "target_binding", None) if turn else None
        if binding and (session_repo_id not in (None, binding.id) or
                        (binding.platform, binding.owner, binding.name) !=
                        (active.platform, active.owner.lower(), active.repo.lower())):
            return tool_error("REPOSITORY_MISMATCH", "审查与目标仓库不一致。")
        if stage == "local" and pull_request_number is not None:
            return tool_error("INVALID_ARGUMENTS", "本地审查不能指定 PR。")
        if stage == "pr":
            if not pull_request_number:
                return tool_error("INVALID_ARGUMENTS", "缺少仓库内 PR 编号。")
            if active.pr_client is not None or ctx.dynamic:
                if not binding or not state:
                    return tool_error("REPOSITORY_MISMATCH", "缺少审查仓库。")
                key = binding.repository_id, pull_request_number
                target = state.review_targets.get(key)
                if target is None:
                    return tool_error("REVIEW_TARGET_REQUIRED", "审查未保存，目标仓库的 PR 缺少快照。")
        if not report_markdown.strip():
            return tool_error("REVIEW_SAVE_FAILED", "审查未保存：report_markdown 不能为空。")
        plan_id = active.plan_id
        if state is not None:
            if bound := current_task():
                plan_id = bound.plan_id
            elif plan_id is None and (plan := current_plan()):
                plan_id = plan.plan_id
        try:
            if target is None:
                version = await current_code_version(
                    active.backend, active.repo_dir, base_ref=base_ref, head_ref=head_ref,
                )
            else:
                version = CodeVersion(
                    target.base_ref, target.base_sha, target.head_ref, target.head_sha,
                    hashlib.sha256(f"{target.base_sha}\n{target.head_sha}".encode()).hexdigest(),
                    dirty=False,
                )
            async with active.database.session() as db:
                pull_request_id = submission_id = task_id = None
                bound = current_task()
                if stage == "pr":
                    pull = await dao.get_pull_request(
                        db, platform=active.platform, owner=active.owner, repo=active.repo, number=pull_request_number,
                    )
                    if not pull or (target and pull.id != target.pull_request_id):
                        return tool_error("REVIEW_TARGET_MISMATCH", "PR 与审查快照的仓库或编号不一致。")
                    pull_request_id = pull.id
                    linked = await dao.get_task_by_pr(
                        db, session=turn.session, session_repo_id=binding.id, pull_request_id=pull.id,
                    ) if binding else None
                    task_id, plan_id = (linked.id, linked.plan_id) if linked else (None, None)
                elif bound and bound.task_id:
                    if not binding or binding.id != bound.session_repo_id:
                        return tool_error("REPOSITORY_MISMATCH", "本地审查与目标仓库不一致。")
                    row = await dao.get_task_repository(
                        db, session=turn.session, task_id=bound.task_id, session_repo_id=binding.id,
                    )
                    if not row or row.task.plan_id != plan_id or row.identity.id != binding.repository_id:
                        return tool_error("REVIEW_TARGET_MISMATCH", "本地审查与任务归属不一致。")
                    task_id = bound.task_id
                    if not version.dirty:
                        submission_id = await db.scalar(select(TaskSubmission.id).where(
                            TaskSubmission.task_id == task_id, TaskSubmission.session_repo_id == bound.session_repo_id,
                            TaskSubmission.commit_sha == version.head_sha,
                        ))
                origin = {
                    "task_id": task_id, "repository_id": binding.repository_id if binding else None,
                    "session_repo_id": binding.id if binding else None, "pr_number": pull_request_number,
                    "repository": f"{active.owner}/{active.repo}",
                }
                review, items = await dao.store_review(
                    db, target=origin if binding else None, submission_id=submission_id,
                    session_id=active.session_id,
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
                    scope_to_target=True,
                    next_action=(
                        "审查结论已保存。需要修改代码时，请由用户确认修复范围。"
                        if active.pr_client is not None
                        else None
                    ),
                )
                payload = {**dao.review_payload(review, items), **origin}
        except (TypeError, ValueError) as exc:
            return tool_error("REVIEW_SAVE_FAILED", f"审查未保存：{exc}")
        if state is not None:
            if target:
                state.reports[key] = review.id
            if turn and turn.resource_key:
                turn.events.review_saved(payload)
            else:
                state.review_id = review.id
                state.review_payload = payload
        text, _, reminder = _review_summary(
            [
                {"severity": item.severity, "status": item.status}
                for item in items
            ],
            stage=stage,
        )
        if active.pr_client is not None:
            reminder = ""
        return (
            f"审查已保存：review_id={review.id}，{text}，"
            f"代码版本 {version.code_revision[:12]}。{reminder}"
        )

    @tool(args_schema=GetReviewArgs)
    async def getReview(review_id: int | None = None, session_repo_id: int | None = None) -> str:
        """读取本会话的审查报告、任务、仓库及提交依据。省略审查编号时返回最近一份。"""
        turn = current_turn()
        if (not turn or turn.session.db_id != ctx.session_id or not turn.session.user_id
                or (ctx.user_id is not None and ctx.user_id != turn.session.user_id)):
            return tool_error("SESSION_MISMATCH", "审查会话不可用。")
        try:
            binding = turn.session.get_repository(session_repo_id) if session_repo_id is not None else None
            async with ctx.database.session() as db:
                payload = await dao.read_session_review(db, session=turn.session, review_id=review_id, binding=binding)
        except ValueError:
            payload = None
        if not payload:
            return tool_error("REVIEW_NOT_FOUND", "指定范围内没有可读取的审查报告。")
        if ctx.coding and payload.get("task_id") and payload.get("session_repo_id"):
            key = payload["task_id"], payload["session_repo_id"]
            # A lookup never touches Git. The next task access must not trust a
            # cached checkout from before the repair request.
            turn.review_checks[key] = payload["review_id"], payload["head_sha"]
            cached = turn.resources.get(key)
            source = cached[1].source if cached else None
            payload = {**payload, "repair_basis": {
                "reviewed_sha": payload["head_sha"],
                "last_checked_pr_head": source.remote if source else None,
                "last_checked_local_head": source.local if source else None,
                "instruction": "原报告仅对应 reviewed_sha。修复前按本次核验的代码逐项确认，不沿用旧结论。",
            }}
        return json.dumps(payload, ensure_ascii=False)

    tools = [save_review, getReview]
    if ctx.pr_client is not None or ctx.dynamic:
        tools.append(prepare_pr_review)
    for item in tools:
        item.handle_validation_error = invalid_arguments
    return tools


__all__ = [
    "CodeVersion",
    "ReviewContext",
    "build_review_tools",
    "current_code_version",
]
