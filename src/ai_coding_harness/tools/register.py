"""Tool registry — 按智能体（主 / 子）分配自定义工具。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.store.base import BaseStore

from ai_coding_harness.agent.profiles import (
    ORCHESTRATE_FORM,
    PLAN_FORM,
    QA_FORM,
    SKILL_CREATOR_FORM,
)
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.server.pull_tracking import PullTracker
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace, workspace_directory, workspace_task
from ai_coding_harness.tools.environment import build_environment_tools
from ai_coding_harness.tools.execution_audit import build_execution_audit_tools
from ai_coding_harness.tools.git import build_git_client, build_pr_tools
from ai_coding_harness.tools.handoff import HandoffContext, build_handoff_tools
from ai_coding_harness.tools.memory import (
    QA_KINDS,
    SAVE_KINDS,
    MemoryContext,
    build_memory_tools,
)
from ai_coding_harness.tools.plan import build_plan_tools
from ai_coding_harness.tools.review import ReviewContext, build_review_tools
from ai_coding_harness.tools.skills import (
    SkillToolContext,
    build_skill_creator_tools,
    build_skill_queries,
)
from ai_coding_harness.tools.structured_plan import (
    DRAFT_TOOLS,
    PLANNER_TOOLS,
    build_list_plan_repositories_tool,
)
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools

# 形态 → 主控除联网工具外还能拿到什么。形态名与 ``agent/profiles.py`` 一一对应：
# 那里定「挂哪些子智能体」、这里定「给哪些主工具」、``prompts._MAIN_PROMPTS`` 定「用哪套
# 角色段」—— 三处必须同时改，只改一处就会配出「有工具但提示词不让用」这类错配。
_FORM_TOOLS: dict[str, tuple[str, ...]] = {
    # 问答：可写经过代码验证的仓库分析文档，但不能写 PR、方案或 coding 任务状态。
    # QA 的 save_repo_memory 还会按 allowed_kinds 限制：可写有证据的 gaps / risks，
    # 但不能写 decision。
    QA_FORM: (
        "get_pr_info",
        "list_pr_comments",
        "read_repo_memory",
        "save_repo_memory",
        "listPlanRepositories",
        "get_skill",
        "list_skill_versions",
        "list_execution_runs",
        "get_execution_summary",
        "list_execution_events",
        "list_execution_checkpoints",
    ),
    # 主控核对方案概要，Coder 按需读取全局约束、步骤清单和具体正文。
    ORCHESTRATE_FORM: (
        "get_pr_info",
        "list_pr_comments",
        "create_pr",
        "comment_pr",
        "close_pr",
        "getPlanReference",
        "getPlanDelivery",
        "get_plan",
        "updatePlanStatus",
        "save_repo_memory",
        "read_repo_memory",
        "getActiveWorkTask",
        "openWorkTask",
        "recordTaskSubmission",
        "updateWorkTask",
        "closeWorkTask",
    ),
}

_PLAN_MAIN_TOOLS = (
    "get_pr_info",
    "list_pr_comments",
    "getPlanReference",
    "read_repo_memory",
    "save_repo_memory",
    *DRAFT_TOOLS,
    "deletePlan",
    "getExecutionEnvironment",
)
_REVIEWING_TOOLS = (
    "get_pr_info",
    "list_pr_comments",
    "read_repo_memory",
    "latestReview",
    "comment_pr",
)


def _by_name(tools: list[BaseTool], name: str) -> list[BaseTool]:
    return [t for t in tools if t.name == name]


def build_main_tools(
    settings: Settings,
    web_search_tool: BaseTool,
    fetch_url_tool: BaseTool,
    session: Session,
    runtime: SandboxRuntime | Workspace,
    *,
    form: str = ORCHESTRATE_FORM,
    database: Database | None = None,
    handoff: HandoffContext | None = None,
    review_only: bool = False,
    store: BaseStore | None = None,
    skill_context: SkillToolContext | None = None,
    assigned_skill_script: BaseTool | None = None,
    audit_thread_id: str | None = None,
    audit_checkpointer: BaseCheckpointSaver | None = None,
    temporary_credentials: TemporaryCredentials | None = None,
) -> list[BaseTool | Callable[[Callable[..., Any] | Runnable[Any, Any]], BaseTool]]:
    """主智能体工具：联网 + 该形态该有的那几个（表见 ``_FORM_TOOLS``）。

    仓库记忆由主控写入。独立 Plan 直接使用现有规划工具。

    交接工具由 ``handoff`` 提供。规划阶段保留本轮只读边界，关闭交接出口。
    """
    online = [web_search_tool, fetch_url_tool]
    user_id = session.user_id
    if form == SKILL_CREATOR_FORM:
        if database is None or store is None or skill_context is None:
            raise ValueError("The skill-creator profile requires a database, store and skill context")
        return online + build_skill_creator_tools(
            database, store, skill_context, user_id, settings.github_access_token
        )
    task = workspace_task(runtime)
    repo = session.repo
    backend = runtime.backend
    repo_dir = workspace_directory(settings, session, runtime)
    needs_repository = session.target_binding is None
    if review_only:
        wanted = _REVIEWING_TOOLS
    elif form == PLAN_FORM:
        wanted = _PLAN_MAIN_TOOLS
    else:
        wanted = _FORM_TOOLS[form]
    if form != QA_FORM and (needs_repository or handoff is not None) and "openWorkTask" not in wanted:
        # The tool must still exist when a bound graph replays its interrupt.
        wanted = (*wanted, "openWorkTask")
    if needs_repository and "listPlanRepositories" not in wanted:
        wanted = (*wanted, "listPlanRepositories")
    review_ctx = (
        ReviewContext(
            database=database,
            session_id=session.db_id,
            platform=repo.platform.value if repo else "",
            owner=repo.owner if repo else "",
            repo=repo.repo if repo else "",
            repo_dir=repo_dir,
            backend=backend,
            plan_id=task.plan_id if task else None,
            settings=settings,
            dynamic=True,
            user_id=user_id,
        )
        if form != QA_FORM and database is not None and (repo is not None or review_only)
        else None
    )
    pulls = (
        PullTracker(
            settings, database, repo, session.db_id, build_git_client(settings, repo),
            store=store, runtime=runtime,
            repo_url=f"{repo.web_url}.git", repo_dir=repo_dir,
        )
        if form != QA_FORM and database is not None and repo is not None else None
    )
    work_task_ctx = (
        WorkTaskContext(
            database,
            session,
            pulls=pulls,
            workspace=runtime if isinstance(runtime, Workspace) else None,
            temporary_credentials=temporary_credentials,
            bind_worktree=needs_repository or handoff is not None,
            repository_only=form != ORCHESTRATE_FORM or review_only,
            settings=settings,
        )
        if form != QA_FORM and database is not None and user_id is not None
        else None
    )

    pool: dict[str, BaseTool] = {
        t.name: t
        for t in build_pr_tools(
            settings,
            repo,
            database=database,
            session_id=session.db_id,
            work_task_ctx=work_task_ctx,
            review_only=review_only,
            pull_tracker=pulls,
            dynamic=True,
            user_id=user_id,
        )
    } if repo is not None or form != QA_FORM else {}
    memory_kinds = (
        QA_KINDS
        if form in (QA_FORM, PLAN_FORM)
        else SAVE_KINDS
        if form == ORCHESTRATE_FORM
        else frozenset()
    )
    memory_tools = build_memory_tools(
        MemoryContext(
            platform=repo.platform.value if repo is not None else "",
            owner=repo.owner if repo is not None else "",
            repo=repo.repo if repo is not None else "",
            backend=backend,
            prefix=settings.memories_prefix,
            allowed_kinds=memory_kinds,
            persist_migration=form != PLAN_FORM and not review_only,
            dynamic=True,
            session_id=session.db_id,
            user_id=user_id,
        )
    ) if backend is not None and (repo is not None or form != QA_FORM) else []
    pool.update({tool.name: tool for tool in memory_tools})
    if form in (ORCHESTRATE_FORM, PLAN_FORM):
        reader = "planner" if form == PLAN_FORM else "coding"
        pool.update({t.name: t for t in build_plan_tools(database, session, settings, reader=reader)})
    if "listPlanRepositories" in wanted and "listPlanRepositories" not in pool:
        tool = build_list_plan_repositories_tool(session)
        pool[tool.name] = tool
    if form == PLAN_FORM or form == QA_FORM:
        pool.update({t.name: t for t in build_environment_tools(
            backend, repo_dir, dynamic=True, qa_read_only=form == QA_FORM,
            session_id=session.db_id, user_id=user_id,
        )})
    if review_ctx is not None:
        pool.update({t.name: t for t in build_review_tools(review_ctx)})
    if work_task_ctx is not None:
        pool.update({t.name: t for t in build_work_task_tools(work_task_ctx)})
    elif review_ctx is not None:
        pool.pop("create_pr", None)
    if form == QA_FORM and database is not None:
        pool.update({tool.name: tool for tool in build_skill_queries(database)})
        if audit_thread_id is not None:
            pool.update({
                tool.name: tool for tool in build_execution_audit_tools(
                    database, session_id=session.db_id, thread_id=audit_thread_id,
                    checkpointer=audit_checkpointer,
                )
            })
    handoff_tools = (
        build_handoff_tools(handoff)
        if handoff is not None and form != PLAN_FORM and not review_only
        else []
    )
    skills = [assigned_skill_script] if assigned_skill_script is not None else []
    return online + [pool[name] for name in wanted if name in pool] + handoff_tools + skills


def build_subagent_tools(
    role: str,
    settings: Settings,
    web_search_tool: BaseTool,
    fetch_url_tool: BaseTool,
    session: Session,
    runtime: SandboxRuntime | Workspace,
    *,
    database: Database | None = None,
    review_only: bool = False,
    store: BaseStore | None = None,
    assigned_skill_script: BaseTool | None = None,
) -> list[BaseTool]:
    """子智能体工具：

    - planner: 方案草稿、查询与维护工具，以及有证据的仓库记忆读写
    - coder: get_plan + recordPlanStep + update_step_definition + list_pr_comments
      （**只读**评论；写代码、commit、push 归 coder，建 PR 归主控）
    - reviewer: list_pr_comments + get_pr_info + 本地审查记录工具
    """
    task = workspace_task(runtime)
    repo = session.repo
    backend = runtime.backend
    repo_dir = workspace_directory(settings, session, runtime)
    pulls = (
        PullTracker(settings, database, repo, session.db_id, build_git_client(settings, repo), store)
        if database is not None and repo is not None else None
    )
    pr_tools = build_pr_tools(
        settings,
        repo,
        database=database,
        session_id=session.db_id,
        pull_tracker=pulls,
        dynamic=True,
        user_id=session.user_id,
    )
    plan_tools = (build_plan_tools(database, session, settings, reader="coder" if role == "coder" else "planner")
                  if database is not None else [])
    review_tools = (
        build_review_tools(
            ReviewContext(
                database=database,
                session_id=session.db_id,
                platform=repo.platform.value if repo is not None else "",
                owner=repo.owner if repo is not None else "",
                repo=repo.repo if repo is not None else "",
                repo_dir=repo_dir,
                backend=backend,
                plan_id=task.plan_id if task else None,
                pr_client=build_git_client(settings, repo) if review_only and repo is not None else None,
                pull_tracker=pulls,
                settings=settings,
                dynamic=True,
                user_id=session.user_id,
            )
        )
        if database is not None and backend is not None and role == "reviewer"
        else []
    )
    memory_tools = (
        build_memory_tools(
            MemoryContext(
                platform=repo.platform.value if repo is not None else "",
                owner=repo.owner if repo is not None else "",
                repo=repo.repo if repo is not None else "",
                backend=backend,
                prefix=settings.memories_prefix,
                allowed_kinds=QA_KINDS if role == "planner" else frozenset(),
                persist_migration=False,
                dynamic=True,
                session_id=session.db_id,
                user_id=session.user_id,
            )
        )
        if backend is not None
        else []
    )
    memory_reads = _by_name(memory_tools, "read_repo_memory")
    environment_tools = (
        build_environment_tools(
            backend, repo_dir, dynamic=True, session_id=session.db_id, user_id=session.user_id,
        )
        if backend is not None and role in {"planner", "coder"}
        else []
    )

    skills = [assigned_skill_script] if assigned_skill_script is not None else []
    if role == "planner":
        return (
            [web_search_tool, fetch_url_tool]
            + [plan_tool for plan_tool in plan_tools if plan_tool.name in PLANNER_TOOLS]
            + memory_reads
            + _by_name(memory_tools, "save_repo_memory")
            + environment_tools
            + skills
        )
    if role == "coder":
        return (
            environment_tools
            + _by_name(plan_tools, "get_plan")
            + _by_name(plan_tools, "recordPlanStep")
            + _by_name(plan_tools, "update_step_definition")
            + _by_name(pr_tools, "list_pr_comments")
            + memory_reads
            + skills
        )
    if role == "reviewer":
        return (
            _by_name(pr_tools, "list_pr_comments")
            + _by_name(pr_tools, "get_pr_info")
            + review_tools
            + memory_reads
            + skills
        )
    return []
