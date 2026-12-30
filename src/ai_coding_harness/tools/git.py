"""PR 工具：在代码平台（Gitee / GitHub）上创建 PR、评论、查询、关闭。

这些工具跑在**宿主进程**里（httpx 直连平台 API），不在沙箱里 shell 出 ``gh`` / ``curl``
—— 沙箱只需要能 push，交付物是 PR。

**平台差异不在这个文件里**：本模块只认 ``PrClient`` 那套方法（见 ``tools/pr_client.py``），
实现由 ``build_git_client`` 按仓库所在平台选（``tools/gitee_client.py`` /
``tools/github_client.py``）。对模型暴露的工具名、入参、返回文案两个平台**同一套**。
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, replace
from typing import Any

import httpx
from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import ConfigDict, Field

from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.core.tool_errors import BindingError, invalid_arguments, tool_error
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao.session_repositories import RepositoryBinding
from ai_coding_harness.db.models import PullRequest
from ai_coding_harness.server.git_receipts import reconcile_git
from ai_coding_harness.server.pr_workspace import pull_head
from ai_coding_harness.server.plan_delivery import list_repository_stages
from ai_coding_harness.server.pull_tracking import (
    PullTracker,
    resolve_pull_repository,
)
from ai_coding_harness.tools.gitee_client import GiteeClient
from ai_coding_harness.tools.github_client import GitHubClient
from ai_coding_harness.tools.pr_client import (
    PrClient,
    PrLookupError,
    _format_pr,
    _format_pr_comments,
    _format_pr_list,
    pull_state,
)
from ai_coding_harness.tools.repository_args import RepositoryArgs
from ai_coding_harness.tools.work_task import WorkTaskContext

logger = logging.getLogger(__name__)

# 旧名（既有测试与外部引用）：``GiteeRepo`` 就是 ``RepoSpec``，``platform`` 默认 Gitee。
GiteeRepo = RepoSpec

__all__ = [
    "GiteeClient",
    "GiteeRepo",
    "PrClient",
    "PrLookupError",
    "RepoSpec",
    "build_git_client",
    "build_pr_tools",
]


def build_git_client(settings: Settings, repo: RepoSpec) -> PrClient:
    """按仓库所在平台选客户端 —— 工具层与记忆闸门**唯一**的平台分叉点。"""
    base_url = settings.api_base_for(repo.platform)
    if repo.platform is Platform.GITHUB:
        return GitHubClient(base_url, repo)
    return GiteeClient(base_url, repo)


@dataclass(frozen=True)
class _PlatformTarget:
    turn: TurnContext
    binding: RepositoryBinding
    tracker: PullTracker
    number: int | None


class CreatePullRequestArgs(RepositoryArgs):
    title: str = Field(description="PR 标题。")
    body: str = Field(description="PR 描述，包含改动内容、原因和验证结果。")
    task_id: int | None = Field(default=None, description="本轮已打开的代码任务编号。")
    head: str = Field(default="", description="兼容参数，绑定任务后从任务读取源分支。")
    base: str = Field(default="", description="兼容参数，绑定任务后从任务读取目标分支。")


class PullRequestNumberArgs(RepositoryArgs):
    model_config = ConfigDict(extra="forbid")
    number: int = Field(gt=0, strict=True, description="PR 编号。")


class CommentPullRequestArgs(PullRequestNumberArgs):
    review_id: int | None = Field(None, gt=0, strict=True, description="已保存的审查报告编号。本轮涉及多个 PR 时必填。")
    body: str = Field(description="评论内容（审查结论与关键问题）。")


class ClosePullRequestArgs(PullRequestNumberArgs):
    comment: str = Field(default="", description="关闭原因，非空时先发布评论再关闭。")


class GetPullRequestArgs(RepositoryArgs):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(description="当前会话已绑定的仓库地址、owner/repo 或 PR 链接。")
    state: str = Field(default="all", description="仓库 PR 状态筛选，open / closed / merged / all。")


async def _verify_delivery_pull(
    tracker: PullTracker, number: int, data: dict, *, head: str, base: str, expected: str, detail: str,
) -> tuple[dict, str | None]:
    """Verify a newly created or discovered PR before recording the delivery."""
    first_sha = pull_head(data)[1]
    try:
        async with asyncio.timeout(10):
            fresh = await tracker.fetch(number)
    except (PrLookupError, TimeoutError, ValueError, OSError):
        fresh = None
    actual = pull_head(fresh)[1] if fresh else ""
    if not actual:
        # An initial response can identify the PR but cannot prove the current version.
        pending = {**data, "head": {"ref": pull_head(data)[0] or head}}
        observed = f"首次响应提交 {first_sha}。" if first_sha else ""
        return pending, tool_error("PR_VERSION_UNKNOWN", f"{detail}{observed}无法查询最新提交，未确认交付，请用户确认。")
    if actual != expected:
        return fresh, tool_error("PR_VERSION_MISMATCH", f"{detail}PR 最新提交 {actual} 与当前提交不一致，"
                                 "未确认交付，请用户确认。")
    target = fresh.get("base")
    if (pull_head(fresh)[0] != head or not isinstance(target, dict) or target.get("ref") != base
            or pull_state(fresh) != "open"):
        return fresh, tool_error("PR_VERSION_MISMATCH", f"{detail}PR 最新提交 {actual}，分支或状态不符，请用户确认。")
    if first_sha and first_sha != expected:
        return fresh, tool_error("PR_VERSION_CHANGED", f"{detail}首次响应提交 {first_sha}，"
                                 f"复查提交 {actual}，请用户确认版本变化。")
    return fresh, None


def _publish_task_pull(turn: TurnContext, task_id: int, key: int, pull: PullRequest) -> None:
    """Publish only after the task association transaction commits."""
    workspace = turn.workspace
    if not workspace or (workspace.task.task_id, workspace.task.session_repo_id) != (task_id, key):
        return
    turn.bind_workspace(turn.session, workspace.with_task(
        replace(workspace.task, pull_request_id=pull.id),
        {**(workspace.details or {}), "status": "active"},
    ))
    if turn.opened_task.get("task_id") == task_id:
        for item in turn.opened_task["repositories"]:
            if item["session_repo_id"] == key:
                item.update(pull_request_id=pull.id, pr_number=pull.number, pr_state=pull.state)
                break


def build_pr_tools(
    settings: Settings,
    repo: RepoSpec | None,
    *,
    database: Database | None = None,
    session_id: int | None = None,
    work_task_ctx: WorkTaskContext | None = None,
    pull_tracker: PullTracker | None = None,
    dynamic: bool = False,
    user_id: int | None = None,
) -> list[BaseTool]:
    """Build the ``create_pr`` / ``comment_pr`` / ``list_pr_comments`` tools bound to a session repo."""
    if repo is None and not dynamic and database is None:
        from ai_coding_harness.agent.middleware.work_task_binding import binding_required

        async def require_binding(**arguments: Any) -> str:
            return binding_required()

        return [
            StructuredTool.from_function(
                coroutine=require_binding, name=name, description=description,
                args_schema=schema,
            )
            for name, description, schema in (
                ("create_pr", "创建或复用 PR，先用 openWorkTask 绑定目标任务及工作区。", CreatePullRequestArgs),
                ("comment_pr", "发布本轮已保存的目标 PR 审查结论。", CommentPullRequestArgs),
                ("list_pr_comments", "读取指定仓库的 PR 评论。", PullRequestNumberArgs),
                ("get_pr_info", "查询指定仓库的 PR。", GetPullRequestArgs),
                ("close_pr", "按用户授权关闭指定仓库的 PR。", ClosePullRequestArgs),
            )
        ]
    async def platform_target(key: int | None, source: str | None = None) -> _PlatformTarget | str:
        turn = current_turn()
        if (not turn or turn.session.db_id != session_id or not turn.session.user_id
                or (user_id is not None and turn.session.user_id != user_id)):
            return tool_error("SESSION_MISMATCH", "无法核对当前 PR 操作的会话和用户。")
        if database is None:
            return tool_error("SERVICE_UNAVAILABLE", "无法核验会话仓库权限，未执行 PR 操作。")
        try:
            scoped, number = await resolve_pull_repository(database, turn.session, key, source)
            selected = scoped.repo
            api = build_git_client(settings, selected)
        except BindingError as exc:
            return tool_error(exc.code, str(exc), **exc.details)
        except ValueError:
            return tool_error("REPOSITORY_MISMATCH", "无法核对会话仓库地址或平台配置。")
        return _PlatformTarget(turn, scoped.target_binding, PullTracker(settings, database, selected, session_id, api), number)

    def delivery_target() -> tuple[RepoSpec | None, PrClient | None, PullTracker | None]:
        turn = current_turn()
        if not isinstance(turn, TurnContext):
            if dynamic or repo is None:
                return None, None, None
            client = build_git_client(settings, repo)
            tracker = pull_tracker
            if tracker is None and database is not None and session_id is not None:
                tracker = PullTracker(settings, database, repo, session_id, client)
            return repo, client, tracker
        if (turn.session.db_id != session_id
                or (user_id is not None and turn.session.user_id != user_id)
                or turn.session.repo is None or turn.workspace is None):
            return None, None, None
        active_repo = turn.session.repo
        active_client = build_git_client(settings, active_repo)
        active_tracker = PullTracker(
            settings, database, active_repo, turn.session.db_id, active_client,
            runtime=turn.runtime,
            repo_url=f"{active_repo.web_url}.git", repo_dir=turn.task.repo_dir,
        ) if database is not None else None
        return active_repo, active_client, active_tracker

    async def register_pull(
        data: dict[str, Any],
        *,
        source: str = dao.PR_SOURCE_AGENT,
        mark_synced: bool = False,
    ) -> tuple[str | None, PullRequest | None]:
        """把平台事实写进 PR 表；返回给模型看的失败提示。"""
        active_repo, _active_client, active_tracker = delivery_target()
        if active_repo is None or active_tracker is None:
            return None, None
        try:
            number = int(data.get("number") or 0)
        except (TypeError, ValueError):
            return "PR 已创建，但登记失败：平台返回的 PR 编号不合法。", None
        if number <= 0:
            return "PR 已创建，但登记失败：平台没有返回 PR 编号。", None
        context = current_turn()
        plan_id = None
        if context:
            plan_id = context.task.plan_id if context.task else context.plan.plan_id
        try:
            pull = await active_tracker.record(data, source=source, plan_id=plan_id, mark_synced=mark_synced)
        except Exception:
            logger.exception("PR 已创建但登记失败：%s/%s#%s", active_repo.owner, active_repo.repo, number)
            return f"PR 已创建，但登记到归属表失败（#{number}）。", None
        return None, pull

    @tool(args_schema=CreatePullRequestArgs)
    async def create_pr(
        title: str,
        body: str,
        task_id: int | None = None,
        head: str = "",
        base: str = "",
        session_repo_id: int | None = None,
    ) -> str:
        """在代码平台（Gitee / GitHub，按本会话仓库所在平台）上创建 Pull Request。

        幂等：若该 head → base 已有**未关闭**的 PR，则核验版本后复用并返回编号与链接，
        不会新建重复 PR（因此无需先自己查一遍）。

        Args:
            title: PR 标题。
            task_id: 主控代码任务编号。新流程必须提供，head/base 从任务记录读取。
            head: 兼容字段；调用方不应依赖自行填写。
            base: 兼容字段；调用方不应依赖自行填写。
            body: PR 描述（改动内容、原因、验证结果）。
        """
        context = current_turn()
        active_repo, active_client, tracker = delivery_target()
        if active_repo is None or active_client is None:
            return tool_error("REPOSITORY_MISMATCH", "当前轮次没有匹配的仓库工作区，PR 工具未执行。")
        state = context.pr if context else None
        bound = context.task if context else None
        work_task_id: int | None = None
        label = pushed_sha = ""
        if work_task_ctx is not None:
            if context is None or context.session.db_id != session_id:
                return tool_error("SESSION_MISMATCH", "当前轮次没有匹配的会话，PR 创建未执行。")
            if task_id is None:
                return tool_error("TASK_REQUIRED", "创建 PR 被拒绝：主控必须传入 task_id。")
            active_task = context.task
            if active_task is None or active_task.task_id != task_id:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：任务与本轮绑定不一致。")
            async with work_task_ctx.database.session() as db:
                initial = await dao.get_task_repository(
                    db, session=context.session, session_repo_id=active_task.session_repo_id, task_id=task_id,
                )
                if not initial or initial.task.plan_id != active_task.plan_id:
                    return tool_error("PR_CREATE_BLOCKED", f"创建 PR 被拒绝：当前仓库没有任务 #{task_id}。")
                expected = initial.latest_commit_sha
                linked_pull = initial.pull
            if not expected:
                return tool_error("PR_CREATE_BLOCKED", "任务还没有候选提交，请先核对当前 commit。")
            label = f"{active_repo.owner}/{active_repo.repo} {initial.branch}，当前提交 {expected}"
            if linked_pull:
                label += f"，已关联 PR #{linked_pull.number} {linked_pull.url}"
                if linked_pull.state != "open":
                    return tool_error("PR_CREATE_BLOCKED", f"{label} 已结束，不自动创建替代 PR。")
            try:
                await reconcile_git(work_task_ctx.database, context, remote=True, expected_commit=expected)
            except ValueError as exc:
                return tool_error("PR_CREATE_BLOCKED", f"{label}。未创建 PR，{exc} 请用户确认。")
            except Exception:  # noqa: BLE001 - never expose sandbox errors
                return tool_error("PR_CREATE_BLOCKED", f"{label}。未创建 PR，无法核验工作区或远端提交，请用户确认。")
            async with work_task_ctx.database.session() as db:
                row = await dao.get_task_repository(
                    db, session=context.session, session_repo_id=active_task.session_repo_id, task_id=task_id,
                )
                if row is None or row.task.plan_id != active_task.plan_id:
                    return tool_error("PR_CREATE_BLOCKED", f"创建 PR 被拒绝：当前仓库没有任务 #{task_id}。")
                if row.pull_request_id != initial.pull_request_id or row.latest_commit_sha != expected:
                    return tool_error("PR_CREATE_BLOCKED", f"{label}。任务提交或关联 PR 已变化，请用户确认。")
                submissions = await dao.submissions_for(db, row.task_id, row.session_repo_id)
                if active_task.plan_id is not None:
                    if state is None or (
                        bound is None or bound.plan_id != active_task.plan_id
                        or session_id is None
                    ):
                        return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：本轮没有匹配的方案执行上下文。")
                    stages = await list_repository_stages(
                        db, session_id=session_id, plan_id=bound.plan_id,
                    )
                    if stages and not any(
                        stage.binding.id == bound.session_repo_id and stage.verified
                        for stage in stages
                    ):
                        return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：当前仓库仍有步骤未验收。")
            if active_task.branch is not None and (
                row.branch, row.base_ref
            ) != (active_task.branch, active_task.base_ref):
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：任务分支与当前方案工作区不一致。")
            if not submissions:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：任务还没有 coder 提交记录。")
            if linked_pull:
                try:
                    async with asyncio.timeout(10):
                        raw, pull = await tracker.lookup(linked_pull.number)
                except Exception:  # noqa: BLE001 - cached PR data is not verification
                    return tool_error("PR_VERSION_UNKNOWN", f"{label}。查询失败，无法确认 PR 最新提交，请用户确认。")
                if pull.id != linked_pull.id or pull.state != "open":
                    return tool_error("PR_CREATE_BLOCKED", f"{label}。关联已变化或 PR 已结束，不自动创建替代 PR。")
                actual = pull_head(raw)[1]
                if not actual:
                    return tool_error("PR_VERSION_UNKNOWN", f"{label}。平台未返回 PR 提交，请用户确认。")
                if (actual != expected or pull.head_sha != expected or row.latest_head_sha != expected
                        or (pull.head_ref, pull.base_ref) != (row.branch, row.base_ref)):
                    return tool_error("PR_VERSION_MISMATCH", f"{label}。PR 提交 {actual}，远端分支提交 "
                                      f"{row.latest_head_sha or '不存在'}，版本或分支不一致，未确认交付，请用户确认。")
                _publish_task_pull(context, task_id, active_task.session_repo_id, pull)
                return f"PR 已存在，直接复用：{pull.url}（编号 {pull.number}，未新建）"
            if row.latest_head_sha != expected:
                return tool_error("PR_CREATE_BLOCKED", f"{label}，远端提交 {row.latest_head_sha or '分支不存在'}。"
                                  "未创建 PR，请用户确认版本差异。")
            if not row.branch or not row.base_ref:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：任务缺少 branch/base_ref。")
            latest = next((s for s in submissions if s.commit_sha == row.latest_commit_sha), None)
            if latest is None or latest.head_sha != latest.commit_sha:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：最新提交缺少推送证据。")
            pushed_sha = latest.head_sha
            head = latest.branch.strip()
            base = latest.base_ref.strip()
            if not head or not base:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：最新 submission 缺少 branch/base_ref。")
            if row.branch != head or row.base_ref != base:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：任务记录与最新 submission 的 branch/base 不一致。")
            work_task_id = row.task_id
        if not head.strip() or not base.strip():
            return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：缺少 head/base。")
        if head.strip() == base.strip():
            return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：head 与 base 不能相同。")
        try:
            existing = await active_client.find_open_pull(head=head, base=base)
        except (httpx.HTTPError, PrLookupError, TimeoutError, ValueError):
            detail = f"{label}。" if work_task_id else ""
            return tool_error("PR_CREATE_BLOCKED", f"{detail}查询已有 PR 失败，未创建新 PR，请用户确认。")
        data = existing
        if data is None:
            try:
                data = await active_client.create_pr(title=title, head=head, base=base, body=body)
            except httpx.HTTPStatusError as exc:
                return tool_error("PR_CREATE_BLOCKED", f"创建 PR 失败：HTTP {exc.response.status_code}")
            except (httpx.RequestError, TimeoutError):
                return tool_error("PR_CREATE_UNKNOWN", f"{label} 创建请求未收到回执，请用户确认平台状态，勿重复创建。")
        if not isinstance(data, dict) or "error" in data:
            return tool_error("PR_CREATE_BLOCKED", "创建 PR 失败，平台返回异常。")
        try:
            number = int(data.get("number") or 0)
        except (ValueError, TypeError):
            number = 0
        issue = None
        if work_task_id is not None:
            if number <= 0:
                return tool_error("PR_LINK_FAILED", f"{label}。平台返回的 PR 编号无效，请确认平台状态，勿重复创建。")
            action = "已创建" if existing is None else "已存在"
            detail = f"{label}。PR #{number} {action} {data.get('html_url') or ''}。"
            data, issue = await _verify_delivery_pull(
                tracker, number, data, head=head, base=base, expected=pushed_sha, detail=detail,
            )
        warning, pull = await register_pull(data, mark_synced=work_task_ctx is None)
        pull_id = pull.id if pull else None
        if work_task_id is not None:
            if pull is None:
                return tool_error("PR_LINK_FAILED", f"{detail}登记失败，请核对平台记录，勿重复创建。")
            try:
                async with work_task_ctx.database.session() as db:
                    linked = await dao.link_work_task_pull(
                        db, session=context.session, session_repo_id=active_task.session_repo_id,
                        plan_id=active_task.plan_id, task_id=work_task_id,
                        pull_request_id=pull_id, pushed_sha=pushed_sha,
                    )
                    if linked is None:
                        raise ValueError("任务关联已变化。")
            except Exception:  # noqa: BLE001 - the remote operation already succeeded
                return tool_error("PR_LINK_FAILED", f"{detail}任务关联登记失败，请先核对，勿重复创建。")
            _publish_task_pull(context, work_task_id, active_task.session_repo_id, pull)
            if issue:
                return issue
            if pull.head_sha != pushed_sha:
                return tool_error("PR_VERSION_MISMATCH", f"{detail}登记版本 {pull.head_sha} 与预期不符，请用户确认。")
        if number > 0 and state is not None:
            refs = {"head": head, "base": base}
            binding = getattr(context.session, "target_binding", None)
            if binding and context.resource_key:
                state.deliveries[binding.repository_id, number] = {
                    "refs": refs, "pull_request_id": pull_id, "task_id": work_task_id,
                }
            else:
                state.number, state.refs = number, refs
        if existing is not None:
            return (
                f"PR 已存在，直接复用：{data.get('html_url')}"
                f"（编号 {number or '?'}，未新建）"
                + (f"\n{warning}" if warning else "")
            )
        return (
            f"PR 已创建：{data.get('html_url')}（编号 {number or '?'}）"
            + (f"\n{warning}" if warning else "")
        )

    @tool(args_schema=CommentPullRequestArgs)
    async def comment_pr(
        number: int, body: str, session_repo_id: int | None = None, review_id: int | None = None,
    ) -> str:
        """在指定 PR 上发布评论（用于代码审查结论）。

        Args:
            number: PR 编号。
            body: 评论内容（审查结论与关键问题）。
        """
        selected = await platform_target(session_repo_id)
        if isinstance(selected, str):
            return selected
        turn, binding = selected.turn, selected.binding
        state = turn.repository_pr.get(binding.id) or turn.pr
        key = binding.repository_id, number
        target = state.review_targets.get(key)
        saved_id = state.reports.get(key)
        if review_id is None:
            reports = {r for item in (state, *turn.repository_pr.values()) for r in item.reports.values()}
            if len(reports) == 1:
                review_id = saved_id
        if not target or not saved_id or review_id != saved_id:
            return tool_error("REVIEW_MISMATCH", "评论未发布，审查报告与目标 PR 不匹配。")
        async with database.session() as db:
            result = await dao.get_review(db, session_id=session_id, review_id=review_id)
            if not result or result[0].stage != "pr" or result[0].pull_request_id != target.pull_request_id:
                return tool_error("REVIEW_MISMATCH", "评论未发布，审查记录与仓库或 PR 不一致。")
            reviewed = result[0].head_sha
        if not re.fullmatch(r"[0-9a-f]{40}", reviewed or ""):
            return tool_error("REVIEW_MISMATCH", f"PR #{number} 评论未发布，报告 #{review_id} 缺少有效的审查提交。")
        label = f"PR #{number} 评论未发布。报告 #{review_id} 审查提交 {reviewed}。"
        try:
            async with asyncio.timeout(10):
                raw = await selected.tracker.fetch(number)
                # Validate the live value before recording it. A missing SHA can leave an old mirror value.
                latest = pull_head(raw)[1]
                if not re.fullmatch(r"[0-9a-f]{40}", latest):
                    return tool_error("PR_SYNC_FAILED", f"{label}平台未返回有效的最新提交。")
                pull = await selected.tracker.record(raw)
        except (PrLookupError, TimeoutError, OSError, ValueError, httpx.HTTPError):
            return tool_error("PR_SYNC_FAILED", f"{label}平台查询失败或返回信息无法核验。")
        if not pull or pull.id != target.pull_request_id:
            return tool_error("REVIEW_MISMATCH", f"{label}审查记录与目标 PR 不一致。")
        if reviewed != latest:
            # A later, explicitly requested review must prepare a fresh snapshot.
            async with state.review_lock:
                if state.review_targets.get(key) is target and state.reports.get(key) == review_id:
                    state.review_targets.pop(key)
                    state.reports.pop(key)
            return tool_error(
                "REVIEW_VERSION_MISMATCH",
                f"{label}PR 最新提交 {latest}。是否基于最新提交重新审查？",
                review_id=review_id, number=number, reviewed_sha=reviewed, latest_sha=latest,
            )
        if (target.head_sha != reviewed or state.review_targets.get(key) is not target
                or state.reports.get(key) != review_id):
            return tool_error("REVIEW_MISMATCH", f"{label}本轮审查快照或报告已变化。")
        try:
            data = await selected.tracker.client.comment_pr(number=number, body=body)
        except httpx.HTTPStatusError as exc:
            return tool_error("PR_COMMENT_FAILED", f"评论失败：HTTP {exc.response.status_code}")
        except httpx.RequestError:
            return tool_error("PR_COMMENT_FAILED", "平台请求失败，请核对远端状态。")
        if not isinstance(data, dict) or "error" in data:
            return tool_error("PR_COMMENT_FAILED", "评论失败，平台返回异常。")
        return f"评论已发布：{data.get('html_url')}"

    @tool(args_schema=PullRequestNumberArgs)
    async def list_pr_comments(number: int, session_repo_id: int | None = None) -> str:
        """读取指定 PR 上已有的评论（含审查结论与问题清单）。

        用于**取回审查原文**：回应某条问题、或据此生成修复方案前先调用它，
        不要凭记忆复述审查结论。

        Args:
            number: PR 编号。
        """
        selected = await platform_target(session_repo_id)
        if isinstance(selected, str):
            return selected
        try:
            data = await selected.tracker.client.list_pull_comments(number=number)
        except httpx.HTTPStatusError as exc:
            return tool_error("PR_QUERY_FAILED", f"获取 PR 评论失败：HTTP {exc.response.status_code}")
        except httpx.RequestError:
            return tool_error("PR_QUERY_FAILED", "平台请求失败，请核对远端状态。")
        if not isinstance(data, list):
            return tool_error("PR_QUERY_FAILED", "获取 PR 评论失败，平台返回异常。")
        return _format_pr_comments(data)

    @tool(args_schema=GetPullRequestArgs)
    async def get_pr_info(source: str, state: str = "all", session_repo_id: int | None = None) -> str:
        """查看仓库的 PR（输入可以是仓库，也可以是某个 PR 链接）。

        支持本会话绑定的 Gitee 与 GitHub 仓库，链接与 session_repo_id 必须指向同一仓库。

        Args:
            source: 仓库地址（``https://gitee.com/<owner>/<repo>``、
                    ``https://github.com/<owner>/<repo>``，或 ``<owner>/<repo>``），
                    或 PR 链接（Gitee ``/pulls/<n>``、GitHub ``/pull/<n>``）。
            state: 当 source 为仓库时，筛选 PR 状态：open / closed / merged / all（默认 all）。
        """
        selected = await platform_target(session_repo_id, source)
        if isinstance(selected, str):
            return selected
        if selected.number is not None:
            try:
                data, _ = await selected.tracker.lookup(selected.number)
            except PrLookupError as exc:
                return tool_error("PR_QUERY_FAILED", f"获取 PR 失败：{exc}")
            return _format_pr(data)

        owner, name = selected.tracker.repo.owner, selected.tracker.repo.repo
        try:
            pulls = await selected.tracker.client.list_pulls(owner=owner, repo=name, state=state)
        except httpx.HTTPStatusError as exc:
            return tool_error("PR_QUERY_FAILED", f"获取 PR 列表失败：HTTP {exc.response.status_code}")
        except httpx.RequestError:
            return tool_error("PR_QUERY_FAILED", "平台请求失败，请核对远端状态。")
        if not isinstance(pulls, list):
            return tool_error("PR_QUERY_FAILED", "获取 PR 列表失败，平台返回异常。")
        if not pulls:
            return f"{owner}/{name} 没有符合条件的 PR。"
        return _format_pr_list(owner, name, pulls)

    @tool(args_schema=ClosePullRequestArgs)
    async def close_pr(number: int, comment: str = "", session_repo_id: int | None = None) -> str:
        """关闭指定 PR（不合并）。

        **调用前必须先向用户说明并获得用户明确同意**。

        Args:
            number: PR 编号。
            comment: 关闭原因；非空时先作为评论发布到该 PR，再关闭。
        """
        selected = await platform_target(session_repo_id)
        if isinstance(selected, str):
            return selected
        # Two parallel calls must not both observe "open" before either posts the reason.
        lock_key = selected.binding.repository_id, number
        async with selected.turn.pull_locks.setdefault(lock_key, asyncio.Lock()):
            return await close_once(selected.tracker, number, comment)

    async def close_once(active_tracker: PullTracker, number: int, comment: str) -> str:
        active_client = active_tracker.client
        try:
            _, current = await active_tracker.lookup(number)
        except PrLookupError as exc:
            return tool_error("PR_CLOSE_FAILED", f"关闭 PR 失败：{exc}")
        if current.state != "open":
            return f"PR #{number} 已结束（{current.state}），未重复关闭。"
        if comment.strip():
            try:
                posted = await active_client.comment_pr(number=number, body=comment)
            except httpx.HTTPStatusError as exc:
                return tool_error("PR_CLOSE_FAILED", f"关闭 PR 失败：发布评论出错 HTTP {exc.response.status_code}")
            except httpx.RequestError:
                return tool_error("PR_CLOSE_FAILED", "平台请求失败，请核对远端状态。")
            if not isinstance(posted, dict) or "error" in posted:
                return tool_error("PR_CLOSE_FAILED", "关闭 PR 失败：发布评论出错，平台返回异常。")
        try:
            data = await active_client.close_pull(number=number)
        except httpx.HTTPStatusError as exc:
            return tool_error("PR_CLOSE_FAILED", f"关闭 PR 失败：HTTP {exc.response.status_code}")
        except httpx.RequestError:
            # The server may already have applied the request. Only read back, never replay.
            data = None
        if isinstance(data, dict) and "error" in data:
            return tool_error("PR_CLOSE_FAILED", "关闭 PR 失败，平台返回异常。")
        try:
            _, current = await active_tracker.lookup(number)
        except PrLookupError as exc:
            return f"已发送关闭请求，PR #{number} 状态待核验：{exc}"
        if current.state != "closed" and data is None:
            return tool_error("PR_CLOSE_FAILED", f"关闭请求未获确认，PR #{number} 当前状态为 {current.state}。")
        if current.state != "closed":
            return f"已发送关闭请求，PR #{number} 当前状态为 {current.state}。"
        return f"PR #{number} 已关闭"

    tools = [create_pr, comment_pr, list_pr_comments, get_pr_info, close_pr]
    for item in tools:
        item.handle_validation_error = invalid_arguments
    return tools
