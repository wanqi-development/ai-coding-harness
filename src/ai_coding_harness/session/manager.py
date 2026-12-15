"""按会话管理沙箱生命周期，按本轮工作区和角色装配智能体。

create_session 只保存会话。ensure_runtime 合并同一 public_id 的并发请求，
创建或重连沙箱。WorkspaceManager 在沙箱中准备独立目录，结果仅供当前轮次使用。
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode
from langgraph.store.base import BaseStore

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.middleware.assembly import MiddlewareContext, get_middleware
from ai_coding_harness.agent.middleware.role_skills import TurnSkills
from ai_coding_harness.agent.profiles import ORCHESTRATE_FORM, PLAN_FORM, QA_FORM, SKILL_CREATOR_FORM, AgentProfile
from ai_coding_harness.agent.prompts import build_main_prompt
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.backends.composite import build_composite_backend
from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
from ai_coding_harness.backends.user_preferences import UserPreferenceStore
from ai_coding_harness.config import Settings
from ai_coding_harness.constants.paths import draft_root, import_root
from ai_coding_harness.core.codeplatform import Platform, RepoSpec
from ai_coding_harness.db import Database, dao
from ai_coding_harness.infra.circuit import CircuitStore
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.safety.git_approval import GitApprovalContext
from ai_coding_harness.safety.permissions import CommandSafety
from ai_coding_harness.sandbox.client import SandboxClient
from ai_coding_harness.sandbox.factory import build_sandbox_provider
from ai_coding_harness.sandbox.skill_scripts import build_script_runner
from ai_coding_harness.session import sandbox_runtime
from ai_coding_harness.session.context import Session, git_credentials_for
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.workspace import Workspace, WorkspaceManager, workspace_directory, workspace_task
from ai_coding_harness.session.skill_drafts import sync_skill_workspace
from ai_coding_harness.session.user_runtime import (
    load_user_runtime_settings,
    settings_for_user,
)
from ai_coding_harness.tools.artifacts import build_artifact_tool
from ai_coding_harness.tools.fetch_url import build_fetch_url_tool
from ai_coding_harness.tools.handoff import HandoffContext
from ai_coding_harness.tools.plan import build_plan_tools
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.tools.command_execute import build_execute_tool, build_invalidate_task_env_tool
from ai_coding_harness.tools.register import build_main_tools, build_subagent_tools
from ai_coding_harness.tools.repo_access import repository_spec, verify_repo_access
from ai_coding_harness.db.dao.session_repositories import add_binding, list_bindings
from ai_coding_harness.tools.skills import SkillToolContext, build_assigned_script_tool
from ai_coding_harness.tools.user_preferences import build_user_preference_tools

logger = logging.getLogger(__name__)


def _model_factory(
    factory: Callable[..., Any],
) -> Callable[[str, int | None], Any]:
    """Accept legacy one-argument test factories while production gets ``user_id``."""
    try:
        parameters = inspect.signature(factory).parameters.values()
        positional = [
            item
            for item in parameters
            if item.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        variadic = any(
            item.kind is inspect.Parameter.VAR_POSITIONAL for item in parameters
        )
        if variadic or len(positional) >= 2:
            return lambda role, user_id: factory(role, user_id)
    except (TypeError, ValueError):
        pass
    return lambda role, _user_id: factory(role)

# 代码工作区状态（sessions.workspace_status）—— 前端据此显示「准备中 / 可用 / 异常」
WORKSPACE_PENDING = "pending"
WORKSPACE_PROVISIONING = "provisioning"
WORKSPACE_READY = "ready"
WORKSPACE_FAILED = "failed"

# 一次 ensure 的整体上限（含重试）。正常耗时约 10s，留到 90s 是给 OpenSandbox 侧
# 慢启动的余量；再慢就按异常处理，让用户点重试，而不是把请求一直挂着。
_ENSURE_TIMEOUT_SECONDS = 90.0


class WorkspaceError(RuntimeError):
    """代码工作区（沙箱）建不出来。

    调用方据此对用户说固定措辞（见 ``service.WORKSPACE_ERROR_MESSAGE``）；本异常的
    文本是原始异常，只进日志（已脱敏）与 ``sessions.workspace_error`` 列，不下发。
    """


@dataclass(frozen=True)
class CreatedSession:
    """新会话及其初始工作区状态。"""

    session: Session
    workspace_status: str


@dataclass
class _Pending:
    """一次在飞的工作区构建。

    既是合流的把手（多个调用方 await 同一个 ``task``），也是**软取消**的通道：删除
    会话或归档时把 ``cancelled`` 置上，构建任务拿到容器后自己回收。刻意不用
    ``task.cancel()`` 硬砍 —— 砍在 ``create`` 中途就永远不知道容器 id，等于漏一个容器。
    也正因为回收由构建任务自己完成，这里不必记 ``sandbox_id``。
    """

    public_id: str
    cancelled: bool = False
    # start() 之前无意义（构建还没起）
    task: asyncio.Task[SandboxRuntime] = field(init=False, repr=False)

    def start(self, coro: Coroutine[Any, Any, SandboxRuntime]) -> None:
        self.task = asyncio.create_task(coro)


class _SandboxCreationError(WorkspaceError):
    """仅标识 provider.create 失败，供构建流程重试。"""


class SessionManager:
    """管理会话（工作区运行时 + 多例智能体）的创建与销毁。

    共享依赖（``model_for`` / web_search / store / checkpointer / database）在应用
    启动时构建一次；工作区按需构建并按会话缓存，智能体按本轮意图构建。

    ``model_for`` 是**按角色取模型**的工厂（路由表见 ``agent/llm.py``）：主智能体按
    形态取（``profile.form``），子智能体按角色取。模型构造很轻（只是建个客户端对象，
    不发请求），每次装配为各角色解析一次。

    ``fallback_for`` 是同口径的**兜底**模型工厂，由中间件工厂按角色调用。

    ``circuit_store`` 是熔断状态的存取（见 ``infra/circuit.py``）：不传就是进程内那份
    模块级单例，配了 Redis 时由装配处换成跨 worker 共享的那份。
    """

    def __init__(
        self,
        *,
        settings: Settings,
        model_for: Callable[[str, int | None], BaseChatModel],
        fallback_for: Callable[[str, int | None], BaseChatModel | None],
        web_search_tool: BaseTool,
        store: BaseStore,
        checkpointer: BaseCheckpointSaver,
        database: Database,
        circuit_store: CircuitStore | None = None,
        skill_model_for: Callable[[str, int | None], BaseChatModel] | None = None,
        temporary_credentials: TemporaryCredentials | None = None,
    ) -> None:
        self._settings = settings
        self._model_for = _model_factory(model_for)
        self._skill_model_for = _model_factory(skill_model_for) if skill_model_for else self._model_for
        self._fallback_for = _model_factory(fallback_for)
        self._web_search = web_search_tool
        self._fetch_url = build_fetch_url_tool()
        self._store = store
        self._checkpointer = checkpointer
        self._db = database
        self._circuit_store = circuit_store
        self._temporary_credentials = temporary_credentials
        self._provider = build_sandbox_provider(settings)
        self._safety = CommandSafety()
        self.workspaces = WorkspaceManager(settings=settings, database=database, store=store, safety=self._safety)
        self._runtimes: dict[str, SandboxRuntime] = {}
        self._pending: dict[str, _Pending] = {}

    def settings_for(self, session: Session) -> Settings:
        """该会话所属用户的设置视图（缓存路径与默认分支按用户覆盖）。"""
        runtime_settings = getattr(session, "runtime_settings", None)
        if runtime_settings is None:
            return self._settings
        return settings_for_user(self._settings, runtime_settings)

    @property
    def store(self) -> BaseStore:
        """持久 Store；仓库记忆在沙箱建立前也要读写。"""
        return self._store

    # -- 会话（只落库）-----------------------------------------------------
    async def create_session(
        self, repositories: Sequence[str], *, user_id: int | None = None,
    ) -> CreatedSession:
        """统一校验仓库，在同一事务内新建会话并绑定全部仓库。"""
        if isinstance(repositories, (str, bytes)) or not repositories:
            raise ValueError("至少选择一个仓库。")
        runtime = await load_user_runtime_settings(self._settings, self._db, user_id)
        settings = settings_for_user(self._settings, runtime)
        specs: list[RepoSpec] = []
        identities = set()
        for url in repositories:
            spec = repository_spec(settings, url)
            identity = (spec.platform, spec.owner.lower(), spec.repo.lower())
            if identity in identities:
                raise ValueError("同一个会话不能重复绑定仓库。")
            identities.add(identity)
            specs.append(spec)
        if settings.verify_repo_access:
            for spec in specs:
                await verify_repo_access(settings, spec)

        public_id = uuid4()
        async with self._db.session() as db:
            row = await dao.create_session(db, public_id=public_id, user_id=user_id)
            for spec in specs:
                await add_binding(
                    db, session_id=row.id, platform=spec.platform.value, owner=spec.owner,
                    name=spec.repo, url=spec.web_url,
                )
            session = Session.from_row(row)
            session.runtime_settings = runtime
            session.set_repositories(await list_bindings(db, row.id))
        logger.info("会话已落库：public_id=%s db_id=%s", public_id, session.db_id)
        return CreatedSession(session=session, workspace_status=WORKSPACE_PROVISIONING)

    @staticmethod
    def thread_id(session: Session) -> str:
        """会话的 checkpoint thread_id。"""
        return session.public_id

    # -- 工作区（异步建，用前等）-------------------------------------------
    def start_provisioning(self, session: Session) -> None:
        """后台开始建工作区，不等结果（``POST /sessions`` 用）。"""
        self._pending_for(session)

    async def ensure_runtime(self, session: Session) -> SandboxRuntime:
        """复用已有运行时，或等待共享构建任务并直接传递构建异常。"""
        public_id = session.public_id
        runtime = self._runtimes.get(public_id)
        if runtime:
            # 轮首续期：用户隔一阵回来时先把沙箱寿命续上（按 SANDBOX_RENEW_INTERVAL_SECONDS
            # 节流，失败只记日志）。运行中那一侧由代理在每次沙箱调用前兜住 —— 一轮可能跑很久，
            # 只靠这一处续期不够（见 ``sandbox/proxy.py::_maybe_renew``）。
            await runtime.sandbox.renew_if_due()
            if runtime.credential_version >= session.credential_version:
                return runtime
            try:
                await self._refresh_sandbox_credentials(session, runtime)
                return runtime
            except Exception:
                logger.exception("沙箱凭据原地刷新失败，转为重建：public_id=%s", public_id)
                await self._destroy_quietly_proxy(runtime.sandbox)
                self._runtimes.pop(public_id, None)

        pending = self._pending_for(session)
        try:
            return await asyncio.wait_for(asyncio.shield(pending.task), _ENSURE_TIMEOUT_SECONDS)
        except TimeoutError as exc:
            raise WorkspaceError("等待代码工作区超时") from exc

    async def capture_restart_recovery(self, session: Session) -> str | None:
        runtime = self._runtimes.get(session.public_id)
        if runtime is None:
            return None
        return await self.workspaces.capture_restart_recovery(session, runtime)

    def plan_close_graph(self, session: Session) -> CompiledStateGraph:
        """Run deletePlan independently of an execution suspended at a Git tool."""
        tools = build_plan_tools(self._db, session, self.settings_for(session))
        tool = next(tool for tool in tools if tool.name == "deletePlan")
        graph = StateGraph(MessagesState)
        graph.add_node("delete_plan", ToolNode([tool]))
        graph.add_edge(START, "delete_plan")
        graph.add_edge("delete_plan", END)
        return graph.compile(checkpointer=self._checkpointer)

    def get_agent(
        self, runtime: SandboxRuntime | Workspace, session: Session, profile: AgentProfile
    ) -> CompiledStateGraph:
        """构建本会话的主智能体 —— **每次现建，不缓存**。

        工具与子智能体按本轮意图装配。Plan 直接使用规划模型和工具，Coding 与审查按角色委派。
        thread 与 checkpointer 按会话共享，跨轮对话连续。

        **为什么不缓存**（2026-10-14 用户口径）：模型与上下文窗口是建实例时读的，缓存住之后
        在设置页改完要重启才生效。每轮现建的代价是一次装配（毫秒级），换来的是「改完立刻生效」。
        """
        settings = self.settings_for(session)
        is_skill_creator = profile.form == SKILL_CREATOR_FORM
        task = workspace_task(runtime)
        repo_dir = task.repo_dir if task else None
        binding_id = task.session_repo_id if task else None
        cwd = workspace_directory(settings, session, runtime) if not is_skill_creator else None
        user_id = getattr(session, "user_id", None)
        script_runner = build_script_runner(settings)
        preference_tools = (
            build_user_preference_tools(UserPreferenceStore(self._store, user_id))
            if user_id is not None and not is_skill_creator
            else []
        )
        git_approval = (
            GitApprovalContext(
                database=self._db,
                session_id=session.db_id,
                repo_dir=cwd,
                backend=runtime.backend,
            )
            if not is_skill_creator else None
        )
        main_skill_role = (
            None if is_skill_creator else "planner" if profile.form == PLAN_FORM else profile.form
        )
        skill_roles = set(profile.subagents)
        if main_skill_role is not None:
            skill_roles.add(main_skill_role)
        turn_skills = TurnSkills(self._db, runtime.sandbox, settings.sandbox_skills_dir, skill_roles)

        async def prepare_skill_workspace() -> None:
            await sync_skill_workspace(
                self._db, runtime.sandbox, session, session.request_actor_id,
                published_root=settings.sandbox_skills_dir,
            )

        needs_repository = not is_skill_creator and binding_id is None
        middleware_context = MiddlewareContext(
            needs_repository=needs_repository,
            settings=settings,
            repo=None if is_skill_creator else session.repo,
            backend=runtime.backend,
            safety=None if is_skill_creator else self._safety,
            git_approval=git_approval,
            project_root_override=repo_dir,
            fallback_model_for=lambda role: self._fallback_for(role, user_id),
            circuit_store=self._circuit_store,
            user_id=user_id,
            skill_draft_root=draft_root(session.public_id) if is_skill_creator else None,
            skill_import_root=import_root(session.public_id) if is_skill_creator else None,
            turn_skills=turn_skills,
            main_skill_role=main_skill_role,
            skill_authoring_sandbox=runtime.sandbox if is_skill_creator else None,
            prepare_skill_workspace=prepare_skill_workspace if is_skill_creator else None,
        )

        def middleware_for(role: str, model: BaseChatModel) -> list[AgentMiddleware]:
            return get_middleware(profile, model=model, context=middleware_context, role=role)

        def assigned_script_tool(role: str) -> BaseTool:
            async def lookup(name: str):
                return await turn_skills.package_for_role(role, name)

            return build_assigned_script_tool(lookup, script_runner)

        skill_context = (
            SkillToolContext(
                sandbox=runtime.sandbox,
                model_for=self._skill_model_for,
                session_id=session.public_id,
                session_db_id=session.db_id,
                request_actor_id=session.request_actor_id,
                script_runner=script_runner,
                published_root=settings.sandbox_skills_dir,
            )
            if is_skill_creator else None
        )
        main_tools = build_main_tools(
            settings,
            self._web_search,
            self._fetch_url,
            session,
            runtime,
            form=profile.form,
            review_only=profile.review_only,
            database=self._db,
            audit_thread_id=SessionManager.thread_id(session),
            audit_checkpointer=self._checkpointer,
            temporary_credentials=getattr(self, "_temporary_credentials", None),
            store=self._store,
            # 规划阶段由工具注册表排除交接出口。
            handoff=HandoffContext(
                manager=self,
                runtime=runtime,
                session=session,
                settings=settings,
                form=profile.form,
            ) if not is_skill_creator else None,
            skill_context=skill_context,
            assigned_skill_script=(
                assigned_script_tool(main_skill_role) if main_skill_role is not None else None
            ),
        )
        sandbox = getattr(runtime, "sandbox", None)
        artifact_tools = (
            [build_artifact_tool(self._settings, sandbox, session.public_id)]
            if sandbox is not None and user_id is not None and not is_skill_creator else []
        )
        if profile.can_deliver or profile.form == QA_FORM:
            main_tools.extend(artifact_tools)
        # 主控的模型只建一次：压缩中间件要用**同一个实例** —— 触发线是按它 profile 上
        # 那个窗口算的（``agent/llm.py::_model_from`` 写进去的那一格）
        main_model = self._model_for(profile.form, user_id)
        sandbox_backend = getattr(runtime.backend, "default", None)
        main_uses_credentials = profile.form in (QA_FORM, ORCHESTRATE_FORM) and not profile.review_only
        coder_uses_credentials = "coder" in profile.subagents and not profile.review_only
        credential_tools = []
        temporary_credentials = getattr(self, "_temporary_credentials", None)
        if (
            (main_uses_credentials or coder_uses_credentials)
            and user_id is not None
            and getattr(session, "request_actor_id", None) in (None, user_id)
            and isinstance(sandbox_backend, OpenSandboxBackend)
        ):
            credential_tools.append(build_execute_tool(
                backend=runtime.backend, sandbox_backend=sandbox_backend,
                database=self._db, settings=settings, session_id=session.db_id, user_id=user_id,
                session_repo_id=binding_id,
                temporary_credentials=temporary_credentials,
                cwd=cwd,
            ))
            if temporary_credentials is not None and profile.form == ORCHESTRATE_FORM and not profile.review_only:
                main_tools.append(build_invalidate_task_env_tool(
                    database=self._db, session_id=session.db_id, user_id=user_id,
                    session_repo_id=binding_id,
                    temporary_credentials=temporary_credentials,
                ))
        subagents = build_subagents(
            tools_by_role={
                role: build_subagent_tools(
                    role, settings, self._web_search, self._fetch_url,
                    session, runtime, database=self._db,
                    review_only=profile.review_only,
                    store=self._store,
                    assigned_skill_script=assigned_script_tool(role),
                ) + preference_tools
                + (artifact_tools if role in {"coder", "reviewer"} else [])
                + (credential_tools if role == "coder" and coder_uses_credentials else [])
                for role in profile.subagents
            },
            model_for=lambda role: self._model_for(role, user_id),
            middleware_for=middleware_for,
            review_only=profile.review_only,
        )
        agent = build_agent(
            model=main_model,
            backend=runtime.backend,
            tools=main_tools + preference_tools + (credential_tools if main_uses_credentials else []),
            store=self._store,
            checkpointer=self._checkpointer,
            system_prompt=build_main_prompt(
                session.repo_url if not needs_repository else "本轮未指定",
                form=profile.form, settings=settings,
                review_only=profile.review_only,
                session_id=session.public_id,
            ) + (
                f"\n本轮唯一可写 Git 工作区：{repo_dir}。"
                "不要切换到其他目录、仓库或分支；Git 任务与 PR 必须使用本轮绑定的工作区。"
                if repo_dir else
                "\n本轮尚未绑定仓库。规划时可列出会话仓库并给步骤指定归属；"
                "用 listPlanRepositories 获取仓库绑定 ID；需要操作或查看仓库时，用 openWorkTask 绑定对应仓库。" if needs_repository else ""
            ),
            middleware=middleware_for(MAIN_AGENT, main_model),
            subagents=subagents,
        )
        logger.info(
            "主智能体构建完成：public_id=%s form=%s",
            session.public_id,
            profile.form,
        )
        return agent

    async def destroy_session(self, *, public_id: str, db_id: int) -> None:
        """销毁会话：软取消在飞的构建 → 终止工作区 → 库里标记 destroyed。

        传入的是 id 而非 ``Session``：会话不在内存时（进程重启过）也走这条路径，那会儿
        手上只有库里的行，没有仓库信息可组装 —— 而销毁并不需要仓库信息。
        """
        logger.info("销毁会话：public_id=%s", public_id)
        pending = self._pending.pop(public_id, None)
        if pending is not None:
            # 构建任务拿到容器后自己回收（见 _Pending 的说明）
            pending.cancelled = True
        runtime = self._runtimes.pop(public_id, None)
        if runtime is not None:
            await runtime.sandbox.destroy()
        else:
            stored = await self._stored_sandbox_id(db_id)
            if stored:
                await self._provider.terminate(stored)
        async with self._db.session() as db:
            await dao.set_session_status(db, db_id, "destroyed")

    # -- 内部：工作区构建 --------------------------------------------------
    def _pending_for(self, session: Session) -> _Pending:
        """取（或起）该会话在飞的构建，同一会话只会有一次。"""
        pending = self._pending.get(session.public_id)
        if pending is not None:
            return pending
        pending = _Pending(public_id=session.public_id)
        pending.start(self._build_runtime(session, pending))
        pending.task.add_done_callback(
            functools.partial(self._on_build_done, pending)
        )
        self._pending[session.public_id] = pending
        return pending

    def _on_build_done(self, pending: _Pending, task: asyncio.Task[SandboxRuntime]) -> None:
        public_id = pending.public_id
        is_current = self._pending.get(public_id) is pending
        if is_current:
            del self._pending[public_id]

        if task.cancelled():
            return
        if task.exception() is not None:
            logger.info("工作区构建失败：public_id=%s", public_id)
            return
        runtime = task.result()
        if is_current and not pending.cancelled:
            self._runtimes.setdefault(public_id, runtime)

    async def _build_runtime(
        self, session: Session, pending: _Pending
    ) -> SandboxRuntime:
        """沙箱创建失败时最多尝试三次，只记录最终的构建结果。"""
        await self._mark(session, WORKSPACE_PROVISIONING, error=None)
        for attempt in range(1, 4):
            if pending.cancelled:
                raise WorkspaceError("代码工作区创建已取消")
            try:
                runtime = await self._provision(session, pending)
                await self._mark(session, WORKSPACE_READY, error=None)
                return runtime
            except Exception as exc:
                if pending.cancelled:
                    raise WorkspaceError("代码工作区创建已取消") from exc
                if isinstance(exc, _SandboxCreationError) and attempt < 3:
                    logger.warning(
                        "沙箱创建失败，准备重试：public_id=%s attempt=%d/3",
                        session.public_id, attempt, exc_info=True,
                    )
                    continue
                await self._mark(session, WORKSPACE_FAILED, error=str(exc))
                logger.exception("工作区构建失败：public_id=%s", session.public_id)
                if isinstance(exc, WorkspaceError):
                    raise
                raise WorkspaceError(str(exc)) from exc

    async def _provision(self, session: Session, pending: _Pending) -> SandboxRuntime:
        async with self._db.session() as db:
            row = await dao.get_session(db, session.db_id)
            if row is None:
                raise WorkspaceError("会话不存在")
            stored = row.sandbox_id
        workspace_id = str(row.workspace_id)
        volumes, volume_name, env = self._runtime_inputs(session, workspace_id=workspace_id)
        client = await self._create_sandbox_client(
            volumes, env, workspace_id, session.public_id, sandbox_id=stored
        )
        try:
            if pending.cancelled:
                raise WorkspaceError("工作区构建已取消")
            sandbox = self._wrap_sandbox(
                client,
                public_id=session.public_id,
                db_id=session.db_id,
                volumes=volumes,
                env=env,
                volume_name=volume_name,
            )
            backend = build_composite_backend(
                OpenSandboxBackend(sandbox, safety=self._safety),
                self._store,
                self._settings.memories_prefix,
            )

            # 回填 sandbox_id / 卷名：既是「下次优先重连」的依据，也是删会话时的回收线索
            async with self._db.session() as db:
                await dao.set_session_sandbox(
                    db, session.db_id, sandbox_id=sandbox.id, workspace_volume=volume_name
                )
            if pending.cancelled:
                raise WorkspaceError("工作区构建已取消")
        except Exception:
            await self._destroy_quietly(client)
            raise
        logger.info("代码工作区就绪：public_id=%s sandbox=%s", session.public_id, sandbox.id)
        return SandboxRuntime(
            sandbox=sandbox,
            backend=backend,
            credential_version=session.credential_version,
        )


    async def _create_sandbox_client(
        self, volumes, env, workspace_id, public_id, sandbox_id: str | None = None,
    ) -> SandboxClient:
        if sandbox_id:
            client = await self._provider.reconnect(sandbox_id, session_id=workspace_id, env=env)
            if client is not None:
                logger.info("工作区重连成功：public_id=%s sandbox=%s", public_id, client.id)
                return client
        try:
            client = await self._provider.create(volumes, env, session_id=workspace_id)
        except Exception as exc:
            raise _SandboxCreationError(str(exc)) from exc
        logger.info("工作区创建完成：public_id=%s sandbox=%s", public_id, client.id)
        return client


    @staticmethod
    def _sandbox_credentials(session: Session) -> tuple[str, str]:
        if session.repo is not None:
            return git_credentials_for(session, session.repo.platform)
        platforms = {binding.platform for binding in session.repositories.values()}
        if len(platforms) != 1:
            return "", ""
        platform, = platforms
        return git_credentials_for(session, Platform.of(platform))

    def _runtime_inputs(
        self, session: Session, *, workspace_id: str
    ) -> tuple[list[Any] | None, str | None, dict[str, str]]:
        """建/重连沙箱的入参：工作区卷（挂 public_id 名下，重建可复用）+ 环境变量。

        环境变量里带沙箱 git 凭据：git 经 GIT_ASKPASS 取（脚本由 provider 推入），令牌
        由 setup 脚本落到 .secrets；令牌与 git 用户名只在有 token 时注入。

        Maven 本地仓库另挂一个缓存卷（``/ai_coding/.m2``）：默认跨会话共享，让「每次构建
        都重新下依赖」变成最多只下一次（见 ``sandbox/volumes.py``）。
        """
        volumes: list[Any] = []
        volume_name = None
        if self._settings.sandbox_volume_enabled:
            from ai_coding_harness.sandbox.volumes import (
                build_maven_cache_volume,
                build_workspace_volume,
                workspace_volume_name,
            )

            volume = build_workspace_volume(self._settings, workspace_id)
            if volume is not None:
                volumes.append(volume)
                volume_name = workspace_volume_name(self._settings, workspace_id)
            cache = build_maven_cache_volume(self._settings, workspace_id)
            if cache is not None:
                volumes.append(cache)
        env = {
            "GIT_ASKPASS": self._settings.git_askpass_path,
            "GIT_TERMINAL_PROMPT": "0",
        }
        token, username = self._sandbox_credentials(session)
        env[self._settings.sandbox_git_token_env] = token
        env[self._settings.sandbox_git_username_env] = username
        env["HARNESS_SESSION_ID"] = workspace_id
        return (volumes or None), volume_name, env

    def validate_workspace_handoff(
        self, *, workspace_id: str, volume_name: str | None, sandbox_id: str | None
    ) -> None:
        """Check that the successor can attach the same persistent workspace."""
        from ai_coding_harness.sandbox.volumes import workspace_volume_name

        backend = self._settings.sandbox_volume_backend.strip().lower()
        if (
            not self._settings.sandbox_volume_enabled
            or backend == "none"
            or volume_name != workspace_volume_name(self._settings, workspace_id)
            or (backend == "pvc" and self._settings.sandbox_volume_delete_on_termination)
        ):
            raise WorkspaceError("当前工作区没有可续接的持久卷")

    def forget_archived_runtime(self, public_id: str) -> None:
        self._runtimes.pop(public_id, None)
        pending = self._pending.pop(public_id, None)
        if pending is not None:
            pending.cancelled = True

    async def _refresh_sandbox_credentials(
        self, session: Session, runtime: SandboxRuntime
    ) -> None:
        """Refresh an existing sandbox without rebuilding it."""
        # Push current askpass/setup scripts first: after a service upgrade an already
        # running sandbox may still have the old username-via-env implementation.
        await self._provider.install_runtime_assets(runtime.sandbox)  # type: ignore[arg-type]
        token, username = self._sandbox_credentials(session)
        result = await runtime.sandbox.run(
            self._settings.sandbox_setup_command,
            envs={
                self._settings.sandbox_git_token_env: token,
                self._settings.sandbox_git_username_env: username,
            },
        )
        if not result.ok:
            raise WorkspaceError(
                f"刷新沙箱凭据失败：{result.stderr or result.text}"
            )
        runtime.credential_version = session.credential_version
        logger.info(
            "沙箱凭据已更新：public_id=%s credential_version=%s",
            session.public_id,
            session.credential_version,
        )

    async def close_local_runtimes(self) -> None:
        """Drop local handles without destroying shared sandbox containers."""
        self._runtimes.clear()

    async def _destroy_quietly_proxy(self, sandbox: Any) -> None:
        try:
            await sandbox.destroy()
        except Exception:
            logger.exception("回收凭据失效的沙箱失败")

    async def _mark(self, session: Session, status: str, *, error: str | None) -> None:
        """落库工作区状态；写库失败只记账，不能让状态记录把主流程带崩。"""
        try:
            async with self._db.session() as db:
                await dao.set_workspace_status(
                    db, session.db_id, status, error=error
                )
        except Exception:
            logger.exception(
                "写工作区状态失败：public_id=%s status=%s", session.public_id, status
            )

    async def _stored_sandbox_id(self, db_id: int) -> str | None:
        """库里记的沙箱 id（可能已被 OpenSandbox 侧回收，重连会失败再回落新建）。"""
        try:
            async with self._db.session() as db:
                row = await dao.get_session(db, db_id)
        except Exception:
            logger.exception("读会话沙箱 id 失败：db_id=%s", db_id)
            return None
        return row.sandbox_id if row is not None else None

    async def _destroy_quietly(self, client: Any) -> None:
        """回收半成品容器；失败只记账 —— 它不能盖掉真正的失败原因。"""
        try:
            await self._provider.destroy(client)
        except Exception:
            logger.exception("回收半成品沙箱失败：sandbox=%s", client.id)

    def _wrap_sandbox(
        self,
        client: Any,
        *,
        public_id: str,
        db_id: int,
        volumes: list[Any] | None,
        env: dict[str, str] | None,
        volume_name: str | None,
    ) -> Any:
        """把裸沙箱包成可用性代理；重建后把新 sandbox_id 回填库。

        重建后继续使用同一个工作区卷。
        """

        async def on_rebuild(new_sandbox_id: str) -> None:
            async with self._db.session() as db:
                await dao.set_session_sandbox(
                    db,
                    db_id,
                    sandbox_id=new_sandbox_id,
                    workspace_volume=volume_name,
                )
            logger.info(
                "沙箱重建后已回填：public_id=%s sandbox=%s", public_id, new_sandbox_id
            )

        from ai_coding_harness.sandbox.proxy import OpenSandboxProxy

        return OpenSandboxProxy(
            settings=self._settings,
            provider=self._provider,
            client=client,
            public_id=public_id,
            volumes=volumes,
            env=env,
            on_rebuild=on_rebuild,
        )
