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
from pydantic import BaseModel, Field

from ai_coding_harness.agent.turn_context import current_pr, current_turn
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import (
    Platform,
    RepoSpec,
    parse_pr_url,
    parse_repo_url,
)
from ai_coding_harness.db import Database, dao
from ai_coding_harness.server.plan_delivery import list_repository_stages
from ai_coding_harness.server.pull_tracking import PullTracker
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


class CreatePullRequestArgs(BaseModel):
    title: str = Field(description="PR 标题。")
    body: str = Field(description="PR 描述，包含改动内容、原因和验证结果。")
    task_id: int | None = Field(default=None, description="当前工作区已绑定的代码任务编号。")
    head: str = Field(default="", description="兼容参数，绑定任务后从任务读取源分支。")
    base: str = Field(default="", description="兼容参数，绑定任务后从任务读取目标分支。")


class PullRequestNumberArgs(BaseModel):
    number: int = Field(description="PR 编号。")


class CommentPullRequestArgs(PullRequestNumberArgs):
    body: str = Field(description="评论内容（审查结论与关键问题）。")


class ClosePullRequestArgs(PullRequestNumberArgs):
    comment: str = Field(default="", description="关闭原因，非空时先发布评论再关闭。")


class GetPullRequestArgs(BaseModel):
    source: str = Field(description="仓库地址、owner/repo 或 PR 链接。")
    state: str = Field(default="all", description="仓库 PR 状态筛选，open / closed / merged / all。")


def build_pr_tools(
    settings: Settings,
    repo: RepoSpec | None,
    *,
    database: Database | None = None,
    session_id: int | None = None,
    work_task_ctx: WorkTaskContext | None = None,
    review_only: bool = False,
    pull_tracker: PullTracker | None = None,
) -> list[BaseTool]:
    """Build the ``create_pr`` / ``comment_pr`` / ``list_pr_comments`` tools bound to a session repo."""
    if repo is None:
        from ai_coding_harness.agent.middleware.work_task_binding import binding_required

        async def require_binding(**arguments: Any) -> str:
            return binding_required(arguments)

        return [
            StructuredTool.from_function(
                coroutine=require_binding, name=name, description=description,
                args_schema=schema,
            )
            for name, description, schema in (
                ("create_pr", "创建或复用 PR，先用 openWorkTask 绑定目标任务及工作区。", CreatePullRequestArgs),
                ("comment_pr", "发布 PR 评论，先用 openWorkTask 绑定目标工作区。", CommentPullRequestArgs),
                ("list_pr_comments", "读取 PR 评论，先用 openWorkTask 绑定目标工作区。", PullRequestNumberArgs),
                ("get_pr_info", "查询 PR，先用 openWorkTask 绑定目标工作区。", GetPullRequestArgs),
                ("close_pr", "按用户授权关闭 PR，先用 openWorkTask 绑定目标工作区。", ClosePullRequestArgs),
            )
        ]
    client = build_git_client(settings, repo)
    tracker = pull_tracker
    if tracker is None and database is not None and session_id is not None:
        tracker = PullTracker(settings, database, repo, session_id, client)

    async def register_pull(
        data: dict[str, Any],
        *,
        source: str = dao.PR_SOURCE_AGENT,
        mark_synced: bool = False,
    ) -> tuple[str | None, int | None]:
        """把平台事实写进 PR 表；返回给模型看的失败提示。"""
        if tracker is None:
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
            pull = await tracker.record(data, source=source, plan_id=plan_id, mark_synced=mark_synced)
        except Exception:
            logger.exception("PR 已创建但登记失败：%s/%s#%s", repo.owner, repo.repo, number)
            return f"PR 已创建，但登记到归属表失败（#{number}）。请检查数据库。", None
        return None, pull.id

    @tool(args_schema=CreatePullRequestArgs)
    async def create_pr(
        title: str,
        body: str,
        task_id: int | None = None,
        head: str = "",
        base: str = "",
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
        state = context.pr if context else None
        bound = context.task if context else None
        work_task_id: int | None = None
        if work_task_ctx is not None:
            if task_id is None:
                return (
                    "创建 PR 被拒绝：主控必须传入 task_id；"
                    "分支和目标分支从 PG 任务记录读取。"
                )
            if not work_task_ctx.matches(task_id):
                return "创建 PR 被拒绝：任务与本轮绑定不一致。"
            async with work_task_ctx.database.session() as db:
                task = await dao.get_task_by_id(
                    db, session=work_task_ctx.session, session_repo_id=work_task_ctx.session_repo_id, task_id=task_id,
                )
                if task is None or task.plan_id != work_task_ctx.plan_id:
                    return f"创建 PR 被拒绝：当前仓库没有任务 #{task_id}。"
                submissions = await dao.submissions_for(db, task.id)
                if work_task_ctx.plan_id is not None:
                    if state is None or (
                        bound is None or bound.plan_id != work_task_ctx.plan_id
                        or session_id is None
                    ):
                        return "创建 PR 被拒绝：本轮没有匹配的方案执行上下文。"
                    stages = await list_repository_stages(
                        db, session_id=session_id, plan_id=bound.plan_id,
                    )
                    if stages and not any(
                        stage.binding.id == bound.session_repo_id and stage.verified
                        for stage in stages
                    ):
                        return "创建 PR 被拒绝：当前仓库仍有步骤未验收。"
            if work_task_ctx.branch is not None and (
                task.branch, task.base_ref
            ) != (work_task_ctx.branch, work_task_ctx.base_ref):
                return "创建 PR 被拒绝：任务分支与当前方案工作区不一致。"
            if not submissions:
                return "创建 PR 被拒绝：任务还没有 coder 提交记录。"
            if not task.latest_head_sha or not task.latest_commit_sha:
                return "创建 PR 被拒绝：任务缺少已验证的 commit/head。"
            if task.latest_head_sha != task.latest_commit_sha:
                return "创建 PR 被拒绝：最新提交还没有成功 push。"
            if not task.branch or not task.base_ref:
                return "创建 PR 被拒绝：任务缺少 branch/base_ref。"
            latest = submissions[-1]
            head = latest.branch.strip()
            base = latest.base_ref.strip()
            if not head or not base:
                return "创建 PR 被拒绝：最新 submission 缺少 branch/base_ref。"
            if task.branch != head or task.base_ref != base:
                return (
                    "创建 PR 被拒绝：任务记录与最新 submission 的 branch/base 不一致"
                    f"（task={task.branch!r}->{task.base_ref!r}，"
                    f"submission={head!r}->{base!r}）。"
                )
            work_task_id = task.id
        if not head.strip() or not base.strip():
            return "创建 PR 被拒绝：缺少 head/base。"
        if head.strip() == base.strip():
            return (
                f"创建 PR 被拒绝：head 与 base 不能相同（{head!r}）。"
                "请修正任务的 branch/base_ref 后重试。"
            )
        try:
            existing = await client.find_open_pull(head=head, base=base)
        except httpx.HTTPStatusError as exc:
            # 查重失败不阻断创建：平台自身会拦截重复 PR，这里只是少一次友好提示。
            logger.warning(
                "查询已有 PR 失败，直接创建：HTTP %s", exc.response.status_code
            )
            existing = None
        data = existing
        if data is None:
            try:
                data = await client.create_pr(title=title, head=head, base=base, body=body)
            except httpx.HTTPStatusError as exc:
                return f"创建 PR 失败：HTTP {exc.response.status_code} {exc.response.text[:500]}"
        if "error" in data:
            return f"创建 PR 失败：{data['error']}"
        number = int(data.get("number") or 0)
        if number > 0 and state is not None:
            state.number = number
            state.refs = {"head": head, "base": base}
        warning, pull_id = await register_pull(data, mark_synced=True)
        if work_task_ctx is not None and work_task_id is not None and pull_id is not None:
            async with work_task_ctx.database.session() as db:
                linked = await dao.link_work_task_pull(
                    db,
                    session=work_task_ctx.session, session_repo_id=work_task_ctx.session_repo_id,
                    plan_id=work_task_ctx.plan_id,
                    task_id=work_task_id,
                    pull_request_id=pull_id,
                )
                plan_id = work_task_ctx.plan_id
                if plan_id is not None and session_id is not None:
                    stages = await list_repository_stages(db, session_id=session_id, plan_id=plan_id)
                    if len(stages) > 1 and all(stage.delivered for stage in stages):
                        plan = await dao.get_plan(db, session_id=session_id, plan_id=plan_id, for_update=True)
                        if plan is not None and plan.status == "executing":
                            await dao.set_plan_status(db, plan_id, "done", session_id=session_id)
            if linked is not None and context and context.workspace:
                workspace = context.workspace
                if workspace.task.task_id == work_task_id:
                    context.bind_workspace(context.session, workspace.with_task(
                        replace(workspace.task, pull_request_id=pull_id),
                        {**(workspace.details or {}), "status": "pr_open"},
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
    async def comment_pr(number: int, body: str) -> str:
        """在指定 PR 上发布评论（用于代码审查结论）。

        Args:
            number: PR 编号。
            body: 评论内容（审查结论与关键问题）。
        """
        if review_only:
            state = current_pr()
            if state is None:
                return "评论未发布：本轮没有已保存的 PR 审查。"
            target = state.review_targets.get(number)
            review = state.review_payload or {}
            if target is None or review.get("pull_request_id") != target.pull_request_id:
                return "评论未发布：请先保存当前目标 PR 的审查结论。"
        try:
            data = await client.comment_pr(number=number, body=body)
        except httpx.HTTPStatusError as exc:
            return f"评论失败：HTTP {exc.response.status_code} {exc.response.text[:500]}"
        if "error" in data:
            return f"评论失败：{data['error']}"
        return f"评论已发布：{data.get('html_url')}"

    @tool(args_schema=PullRequestNumberArgs)
    async def list_pr_comments(number: int) -> str:
        """读取指定 PR 上已有的评论（含审查结论与问题清单）。

        用于**取回审查原文**：回应某条问题、或据此生成修复方案前先调用它，
        不要凭记忆复述审查结论。

        Args:
            number: PR 编号。
        """
        try:
            data = await client.list_pull_comments(number=number)
        except httpx.HTTPStatusError as exc:
            return f"获取 PR 评论失败：HTTP {exc.response.status_code} {exc.response.text[:300]}"
        if isinstance(data, dict):
            return f"获取 PR 评论失败：{data.get('error', '接口返回了非列表结果')}"
        return _format_pr_comments(data)

    @tool(args_schema=GetPullRequestArgs)
    async def get_pr_info(source: str, state: str = "all") -> str:
        """查看仓库的 PR（输入可以是仓库，也可以是某个 PR 链接）。

        Gitee 与 GitHub 都支持；**贴的是哪个平台的链接就查哪个**，与会话仓库不必同平台。

        Args:
            source: 仓库地址（``https://gitee.com/<owner>/<repo>``、
                    ``https://github.com/<owner>/<repo>``，或 ``<owner>/<repo>``），
                    或 PR 链接（Gitee ``/pulls/<n>``、GitHub ``/pull/<n>``）。
            state: 当 source 为仓库时，筛选 PR 状态：open / closed / merged / all（默认 all）。
        """
        normalized = _normalize_source(source, repo.platform)

        # 1) PR 链接 → 单个 PR 详情
        try:
            platform, owner, name, number = parse_pr_url(normalized)
        except ValueError:
            number = None
        if number is not None:
            target = build_git_client(
                settings, _spec_for(settings, repo, platform, owner, name)
            )
            try:
                data = await target.get_pull(owner=owner, repo=name, number=number)
            except httpx.HTTPStatusError as exc:
                return f"获取 PR 失败：HTTP {exc.response.status_code} {exc.response.text[:300]}"
            if isinstance(data, dict) and "error" in data:
                return f"获取 PR 失败：{data['error']}"
            if (
                tracker is not None and platform is repo.platform
                and owner.casefold() == repo.owner.casefold()
                and name.casefold() == repo.repo.casefold()
                and isinstance(data, dict)
            ):
                await tracker.observe(data)
            return _format_pr(data)

        # 2) 仓库 → PR 列表
        try:
            platform, owner, name = parse_repo_url(normalized)
        except ValueError:
            return f"无法解析：{source}（应为仓库地址或 PR 链接）"
        target = build_git_client(
            settings, _spec_for(settings, repo, platform, owner, name)
        )
        try:
            pulls = await target.list_pulls(owner=owner, repo=name, state=state)
        except httpx.HTTPStatusError as exc:
            return f"获取 PR 列表失败：HTTP {exc.response.status_code} {exc.response.text[:300]}"
        if isinstance(pulls, dict) and "error" in pulls:
            return f"获取 PR 列表失败：{pulls['error']}"
        if not pulls:
            return f"{owner}/{name} 没有符合条件的 PR。"
        return _format_pr_list(owner, name, pulls)

    @tool(args_schema=ClosePullRequestArgs)
    async def close_pr(number: int, comment: str = "") -> str:
        """关闭指定 PR（不合并）。

        **调用前必须先向用户说明并获得用户明确同意**。

        Args:
            number: PR 编号。
            comment: 关闭原因；非空时先作为评论发布到该 PR，再关闭。
        """
        if comment.strip():
            try:
                posted = await client.comment_pr(number=number, body=comment)
            except httpx.HTTPStatusError as exc:
                return (
                    f"关闭 PR 失败：发布评论出错 "
                    f"HTTP {exc.response.status_code} {exc.response.text[:300]}"
                )
            if isinstance(posted, dict) and "error" in posted:
                return f"关闭 PR 失败：发布评论出错 {posted['error']}"
        try:
            data = await client.close_pull(number=number)
        except httpx.HTTPStatusError as exc:
            return f"关闭 PR 失败：HTTP {exc.response.status_code} {exc.response.text[:500]}"
        if isinstance(data, dict) and "error" in data:
            return f"关闭 PR 失败：{data['error']}"
        if tracker is not None:
            await tracker.observe({
                **data, "number": number, "state": "merged" if pull_state(data) == "merged" else "closed",
            })
        return f"PR #{number} 已关闭"

    return [create_pr, comment_pr, list_pr_comments, get_pr_info, close_pr]
