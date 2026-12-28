"""PR 工具：在代码平台（Gitee / GitHub）上创建 PR、评论、查询、关闭。

这些工具跑在**宿主进程**里（httpx 直连平台 API），不在沙箱里 shell 出 ``gh`` / ``curl``
—— 沙箱只需要能 push，交付物是 PR。

**平台差异不在这个文件里**：本模块只认 ``PrClient`` 那套方法（见 ``tools/pr_client.py``），
实现由 ``build_git_client`` 按仓库所在平台选（``tools/gitee_client.py`` /
``tools/github_client.py``）。对模型暴露的工具名、入参、返回文案两个平台**同一套**。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

import httpx
from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import Field

from ai_coding_harness.agent.turn_context import TurnContext, current_pr, current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import (
    Platform,
    RepoSpec,
    parse_pr_url,
    parse_repo_url,
)
from ai_coding_harness.core.tool_errors import invalid_arguments, tool_error
from ai_coding_harness.db import Database, dao
from ai_coding_harness.server.git_receipts import reconcile_git
from ai_coding_harness.server.plan_delivery import list_repository_stages
from ai_coding_harness.server.pull_tracking import PullTracker, refresh_task_pulls
from ai_coding_harness.tools.gitee_client import GiteeClient
from ai_coding_harness.tools.github_client import GitHubClient
from ai_coding_harness.tools.pr_client import (
    PrClient,
    PrLookupError,
    _format_pr,
    _format_pr_comments,
    _format_pr_list,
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


def _normalize_source(source: str, platform: Platform) -> str:
    """把 ``owner/repo`` 或 ``owner/repo/pulls|pull/n`` 归一化为完整 URL。

    只写了 ``owner/repo`` 时按**本会话**的平台补域名（贴的链接则自带域名，不受影响）。
    """
    text = source.strip()
    if "://" not in text:
        text = f"https://{platform.host}/" + text.lstrip("/")
    return text


def _spec_for(
    settings: Settings,
    repo: RepoSpec,
    platform: Platform,
    owner: str,
    name: str,
) -> RepoSpec:
    """给「按链接 / 按地址查」的目标仓库造一份规格。

    就是本会话这个仓库时沿用会话凭据；换了平台就取该平台配置里的令牌 ——
    跨平台查别人的 PR 只能这样（会话里只装着一个平台的令牌）。
    """
    if platform is repo.platform and owner == repo.owner and name == repo.repo:
        return repo
    return RepoSpec(
        platform=platform, owner=owner, repo=name, token=settings.token_for(platform)
    )


class CreatePullRequestArgs(RepositoryArgs):
    title: str = Field(description="PR 标题。")
    body: str = Field(description="PR 描述，包含改动内容、原因和验证结果。")
    task_id: int | None = Field(default=None, description="本轮已打开的代码任务编号。")
    head: str = Field(default="", description="兼容参数，绑定任务后从任务读取源分支。")
    base: str = Field(default="", description="兼容参数，绑定任务后从任务读取目标分支。")


class PullRequestNumberArgs(RepositoryArgs):
    number: int = Field(description="PR 编号。")


class CommentPullRequestArgs(PullRequestNumberArgs):
    review_id: int | None = Field(None, gt=0, strict=True, description="已保存的审查报告编号。本轮涉及多个 PR 时必填。")
    body: str = Field(description="评论内容（审查结论与关键问题）。")


class ClosePullRequestArgs(PullRequestNumberArgs):
    comment: str = Field(default="", description="关闭原因，非空时先发布评论再关闭。")


class GetPullRequestArgs(RepositoryArgs):
    source: str = Field(description="仓库地址、owner/repo 或 PR 链接。")
    state: str = Field(default="all", description="仓库 PR 状态筛选，open / closed / merged / all。")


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
    if repo is None and not dynamic:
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
    client = build_git_client(settings, repo) if repo is not None else None
    tracker = pull_tracker
    if tracker is None and database is not None and session_id is not None and repo is not None and client is not None:
        tracker = PullTracker(settings, database, repo, session_id, client)

    def active_target() -> tuple[RepoSpec | None, PrClient | None, PullTracker | None]:
        turn = current_turn()
        if not isinstance(turn, TurnContext):
            if dynamic:
                return None, None, None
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
    ) -> tuple[str | None, int | None]:
        """把平台事实写进 PR 表；返回给模型看的失败提示。"""
        active_repo, _active_client, active_tracker = active_target()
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
        return None, pull.id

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

        幂等：若该 head → base 已有**未关闭**的 PR，则直接复用并返回它的编号与链接，
        不会新建重复 PR（因此无需先自己查一遍）。

        Args:
            title: PR 标题。
            task_id: 主控代码任务编号。新流程必须提供，head/base 从任务记录读取。
            head: 兼容字段；调用方不应依赖自行填写。
            base: 兼容字段；调用方不应依赖自行填写。
            body: PR 描述（改动内容、原因、验证结果）。
        """
        context = current_turn()
        active_repo, active_client, _active_tracker = active_target()
        if active_repo is None or active_client is None:
            return tool_error("REPOSITORY_MISMATCH", "当前轮次没有匹配的仓库工作区，PR 工具未执行。")
        state = context.pr if context else None
        bound = context.task if context else None
        work_task_id: int | None = None
        if work_task_ctx is not None:
            if context is None or context.session.db_id != session_id:
                return tool_error("SESSION_MISMATCH", "当前轮次没有匹配的会话，PR 创建未执行。")
            if task_id is None:
                return tool_error("TASK_REQUIRED", "创建 PR 被拒绝：主控必须传入 task_id。")
            active_task = context.task
            if active_task is None or active_task.task_id != task_id:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：任务与本轮绑定不一致。")
            try:
                links = await refresh_task_pulls(work_task_ctx.database, context.session,
                                                 task_id=task_id, settings=settings, binding_id=active_task.session_repo_id)
                if links and links.get(active_task.session_repo_id):
                    async with work_task_ctx.database.session() as db:
                        row = await dao.get_task_repository(
                            db, session=context.session, session_repo_id=active_task.session_repo_id, task_id=task_id,
                        )
                        if row is None or not row.pull or row.pull.id != links[active_task.session_repo_id]:
                            return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：关联 PR 已变化。")
                        if row.pull.state != "open":
                            return tool_error("PR_CREATE_BLOCKED", f"关联 PR #{row.pull.number} 已结束，不自动创建替代 PR。")
                        return f"PR 已存在，直接复用：{row.pull.url}（编号 {row.pull.number}，未新建）"
                await reconcile_git(work_task_ctx.database, context, remote=True)
            except ValueError as exc:
                return tool_error("PR_CREATE_BLOCKED", f"创建 PR 被拒绝：{exc}")
            except Exception:  # noqa: BLE001 - fail closed without exposing credentials
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：无法核验工作区和远端提交。")
            async with work_task_ctx.database.session() as db:
                row = await dao.get_task_repository(
                    db, session=context.session, session_repo_id=active_task.session_repo_id, task_id=task_id,
                )
                if row is None or row.task.plan_id != active_task.plan_id:
                    return tool_error("PR_CREATE_BLOCKED", f"创建 PR 被拒绝：当前仓库没有任务 #{task_id}。")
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
            if not row.latest_head_sha or not row.latest_commit_sha:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：任务缺少已验证的 commit/head。")
            if row.latest_head_sha != row.latest_commit_sha:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：最新提交还没有成功 push。")
            if not row.branch or not row.base_ref:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：任务缺少 branch/base_ref。")
            latest = next((s for s in submissions if s.commit_sha == row.latest_commit_sha), None)
            if latest is None or latest.head_sha != latest.commit_sha:
                return tool_error("PR_CREATE_BLOCKED", "创建 PR 被拒绝：最新提交缺少推送证据。")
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
        except (httpx.HTTPError, PrLookupError):
            return tool_error("PR_CREATE_BLOCKED", "查询已有 PR 失败，未创建新 PR。")
        data = existing
        if data is None:
            try:
                data = await active_client.create_pr(title=title, head=head, base=base, body=body)
            except httpx.HTTPStatusError as exc:
                return tool_error("PR_CREATE_BLOCKED", f"创建 PR 失败：HTTP {exc.response.status_code}")
        if "error" in data:
            return tool_error("PR_CREATE_BLOCKED", "创建 PR 失败，平台返回异常。")
        number = int(data.get("number") or 0)
        warning, pull_id = await register_pull(data, mark_synced=True)
        if number > 0 and state is not None:
            refs = {"head": head, "base": base}
            binding = getattr(context.session, "target_binding", None)
            if binding and context.resource_key:
                state.deliveries[binding.repository_id, number] = {
                    "refs": refs, "pull_request_id": pull_id, "task_id": work_task_id,
                }
            else:
                state.number, state.refs = number, refs
        if work_task_ctx is not None and work_task_id is not None and pull_id is not None:
            async with work_task_ctx.database.session() as db:
                active_task = context.task
                if active_task is None or active_task.task_id != work_task_id:
                    return "PR 已创建，但当前绑定任务已变化，平台归属登记未更新。"
                linked = await dao.link_work_task_pull(
                    db,
                    session=context.session, session_repo_id=active_task.session_repo_id,
                    plan_id=active_task.plan_id,
                    task_id=work_task_id,
                    pull_request_id=pull_id,
                )
            if linked is not None and context and context.workspace:
                workspace = context.workspace
                if workspace.task.task_id == work_task_id:
                    context.bind_workspace(context.session, workspace.with_task(
                        replace(workspace.task, pull_request_id=pull_id),
                        {**(workspace.details or {}), "status": "active"},
                    ))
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
        _active_repo, active_client, _active_tracker = active_target()
        if active_client is None:
            return tool_error("REPOSITORY_MISMATCH", "当前轮次没有匹配的仓库工作区，PR 工具未执行。")
        state = current_pr()
        if state is None:
            return tool_error("PR_COMMENT_FAILED", "评论未发布：本轮没有已保存的 PR 审查。")
        turn = current_turn()
        binding = turn.session.target_binding
        if not binding or session_repo_id not in (None, binding.id):
            return tool_error("REPOSITORY_MISMATCH", "评论未发布，目标仓库不一致。")
        key = binding.repository_id, number
        target = state.review_targets.get(key)
        saved_id = state.reports.get(key)
        if review_id is None:
            reports = {r for item in (state, *turn.repository_pr.values()) for r in item.reports.values()}
            if len(reports) == 1:
                review_id = saved_id
        if not target or not saved_id or review_id != saved_id:
            return tool_error("REVIEW_MISMATCH", "评论未发布，审查报告与目标 PR 不匹配。")
        if database is not None:
            try:
                _, pull = await _active_tracker.lookup(number)
            except PrLookupError:
                return tool_error("PR_SYNC_FAILED", "评论未发布，无法核验目标 PR。")
            async with database.session() as db:
                result = await dao.get_review(db, session_id=session_id, review_id=review_id)
                if (not pull or pull.id != target.pull_request_id or not result
                        or result[0].stage != "pr" or result[0].pull_request_id != pull.id):
                    return tool_error("REVIEW_MISMATCH", "评论未发布，审查记录与仓库或 PR 不一致。")
        try:
            data = await active_client.comment_pr(number=number, body=body)
        except httpx.HTTPStatusError as exc:
            return tool_error("PR_COMMENT_FAILED", f"评论失败：HTTP {exc.response.status_code}")
        if "error" in data:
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
        _active_repo, active_client, _active_tracker = active_target()
        if active_client is None:
            return tool_error("REPOSITORY_MISMATCH", "当前轮次没有匹配的仓库工作区，PR 工具未执行。")
        try:
            data = await active_client.list_pull_comments(number=number)
        except httpx.HTTPStatusError as exc:
            return tool_error("PR_QUERY_FAILED", f"获取 PR 评论失败：HTTP {exc.response.status_code}")
        if isinstance(data, dict):
            return tool_error("PR_QUERY_FAILED", "获取 PR 评论失败，平台返回异常。")
        return _format_pr_comments(data)

    @tool(args_schema=GetPullRequestArgs)
    async def get_pr_info(source: str, state: str = "all", session_repo_id: int | None = None) -> str:
        """查看仓库的 PR（输入可以是仓库，也可以是某个 PR 链接）。

        Gitee 与 GitHub 都支持；**贴的是哪个平台的链接就查哪个**，与会话仓库不必同平台。

        Args:
            source: 仓库地址（``https://gitee.com/<owner>/<repo>``、
                    ``https://github.com/<owner>/<repo>``，或 ``<owner>/<repo>``），
                    或 PR 链接（Gitee ``/pulls/<n>``、GitHub ``/pull/<n>``）。
            state: 当 source 为仓库时，筛选 PR 状态：open / closed / merged / all（默认 all）。
        """
        active_repo, _active_client, active_tracker = active_target()
        if active_repo is None:
            return tool_error("REPOSITORY_MISMATCH", "当前轮次没有匹配的仓库工作区，PR 工具未执行。")
        normalized = _normalize_source(source, active_repo.platform)

        # 1) PR 链接 → 单个 PR 详情
        try:
            platform, owner, name, number = parse_pr_url(normalized)
        except ValueError:
            number = None
        if number is not None:
            try:
                if (active_tracker is not None and platform is active_repo.platform
                        and owner.casefold() == active_repo.owner.casefold()
                        and name.casefold() == active_repo.repo.casefold()):
                    data, _ = await active_tracker.lookup(number)
                else:
                    target = build_git_client(settings, _spec_for(settings, active_repo, platform, owner, name))
                    data = await target.get_pull(owner=owner, repo=name, number=number)
            except PrLookupError as exc:
                return tool_error("PR_QUERY_FAILED", f"获取 PR 失败：{exc}")
            except httpx.HTTPError:
                return tool_error("PR_QUERY_FAILED", "获取 PR 失败。")
            if not isinstance(data, dict) or data.get("error") or str(data.get("number")) != str(number):
                return tool_error("PR_QUERY_FAILED", "获取 PR 失败：平台未返回指定 PR。")
            return _format_pr(data)

        # 2) 仓库 → PR 列表
        try:
            platform, owner, name = parse_repo_url(normalized)
        except ValueError:
            return tool_error("PR_QUERY_FAILED", "无法解析仓库地址或 PR 链接。")
        target = build_git_client(
            settings, _spec_for(settings, active_repo, platform, owner, name)
        )
        try:
            pulls = await target.list_pulls(owner=owner, repo=name, state=state)
        except httpx.HTTPStatusError as exc:
            return tool_error("PR_QUERY_FAILED", f"获取 PR 列表失败：HTTP {exc.response.status_code}")
        if isinstance(pulls, dict) and "error" in pulls:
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
        _active_repo, active_client, active_tracker = active_target()
        if active_client is None:
            return tool_error("REPOSITORY_MISMATCH", "当前轮次没有匹配的仓库工作区，PR 工具未执行。")
        if active_tracker is not None:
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
            if isinstance(posted, dict) and "error" in posted:
                return tool_error("PR_CLOSE_FAILED", "关闭 PR 失败：发布评论出错，平台返回异常。")
        try:
            data = await active_client.close_pull(number=number)
        except httpx.HTTPStatusError as exc:
            return tool_error("PR_CLOSE_FAILED", f"关闭 PR 失败：HTTP {exc.response.status_code}")
        if isinstance(data, dict) and "error" in data:
            return tool_error("PR_CLOSE_FAILED", "关闭 PR 失败，平台返回异常。")
        if active_tracker is not None:
            try:
                _, current = await active_tracker.lookup(number)
            except PrLookupError as exc:
                return f"已发送关闭请求，PR #{number} 状态待核验：{exc}"
            if current.state != "closed":
                return f"已发送关闭请求，PR #{number} 当前状态为 {current.state}。"
        return f"PR #{number} 已关闭"

    tools = [create_pr, comment_pr, list_pr_comments, get_pr_info, close_pr]
    for item in tools:
        item.handle_validation_error = invalid_arguments
    return tools
