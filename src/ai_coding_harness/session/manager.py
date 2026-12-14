"""Session management — per-session workspace runtime + per-task-type agents (multiton).

**会话与工作区（沙箱）解耦**：``create_session`` 只落库（毫秒级），工作区由
``ensure_runtime`` 另行构建。原因是建工作区（建容器 ~5s + 推资产/初始化 ~6s）比用户点
「新建会话」慢一个数量级，绑在一起就意味着接口一直挂着、失败只能新建会话重来。

构建结果按 ``public_id`` **合流**：并发调用只会建一次；失败语义（重试几次、对用户说什么）
由调用方定，管理器只负责「建不出来就报失败」并把状态落库。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import shlex
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from datetime import timedelta
from typing import Any
from uuid import uuid4

from deepagents.backends import BackendProtocol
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
from ai_coding_harness.core.codeplatform import Platform, RepoSpec, parse_repo_url
from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.models import PlanCheckout
from ai_coding_harness.server.plan_delivery import list_repository_stages, next_repository_stage
from ai_coding_harness.server.plan_worktree import PlanWorktree, repository_checkout_command, repository_command
from ai_coding_harness.infra.circuit import CircuitStore
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.safety.git_approval import GitApprovalContext
from ai_coding_harness.safety.permissions import CommandSafety
from ai_coding_harness.sandbox.factory import build_sandbox_provider
from ai_coding_harness.sandbox.skill_scripts import build_script_runner
from ai_coding_harness.session.skill_drafts import sync_skill_workspace
from ai_coding_harness.session.user_runtime import (
    UserRuntimeSettings,
    load_user_runtime_settings,
    settings_for_user,
)
from ai_coding_harness.tools.artifacts import build_artifact_tool
from ai_coding_harness.tools.fetch_url import build_fetch_url_tool
from ai_coding_harness.tools.handoff import HandoffContext
from ai_coding_harness.tools.plan import PlanContext, build_plan_tools
from ai_coding_harness.infra.temporary_credentials import TemporaryCredentials
from ai_coding_harness.tools.command_execute import build_execute_tool, build_invalidate_task_env_tool
from ai_coding_harness.tools.register import build_main_tools, build_subagent_tools
from ai_coding_harness.tools.repo_access import repository_spec, verify_repo_access
from ai_coding_harness.db.dao.session_repositories import RepositoryBinding, add_binding, list_bindings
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


@dataclass
class Session:
    """一次会话的标识与仓库信息 —— 不含运行时资源（沙箱在后端是**可弃**的）。"""

    public_id: str  # 对外会话 ID（uuid）
    db_id: int  # 业务库内部主键
    repo: RepoSpec
    repo_url: str
    user_id: int | None = None
    runtime_settings: UserRuntimeSettings | None = None
    status: str = "active"
    credential_version: int = 0
    session_version: int = 0
    request_actor_id: int | None = None
    repositories: tuple[RepositoryBinding, ...] = ()


@dataclass(frozen=True)
class CreatedSession:
    """建会话的结果。

    ``reused`` 为真表示这个仓库已经有活跃会话，本次没有新建、也没建工作区：调用方
    不要再踢 ``start_provisioning``（工作区可能早就是 ready，再踢一次等于白等一趟重连），
    直接打开既有会话即可。
    """

    session: Session
    reused: bool
    workspace_status: str


@dataclass
class SessionRuntime:
    """会话的运行时资源：沙箱 + 文件后端。

    **不再缓存主智能体**（2026-10-14 用户口径：「热生效，每次都创建一个新的 agent，不缓存 agent」）：
    模型 / 上下文窗口这些值是**建实例时读**的，缓存住就换不动 —— 于是设置页里改完要重启才生效。
    改成每轮现建之后，改完下一轮就是新的（代价是每轮多一次装配，实测这点开销换来的是「热生效」）。
    """

    sandbox: Any
    backend: BackendProtocol
    credential_version: int = 0
    repo_dir: str | None = None
    plan_id: int | None = None
    session_repo_id: int | None = None
    branch: str | None = None
    base_ref: str | None = None
    pull_request_id: int | None = None


@dataclass
class _Pending:
    """一次在飞的工作区构建。

    既是合流的把手（多个调用方 await 同一个 ``task``），也是**软取消**的通道：删除
    会话或整体超时时把 ``cancelled`` 置上，构建任务拿到容器后自己回收。刻意不用
    ``task.cancel()`` 硬砍 —— 砍在 ``create`` 中途就永远不知道容器 id，等于漏一个容器。
    也正因为回收由构建任务自己完成，这里不必记 ``sandbox_id``。
    """

    public_id: str
    cancelled: bool = False
    # start() 之前无意义（构建还没起）
    task: asyncio.Task[SessionRuntime] = field(init=False, repr=False)

    def start(self, coro: Coroutine[Any, Any, SessionRuntime]) -> None:
        self.task = asyncio.create_task(coro)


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
        self._runtimes: dict[str, SessionRuntime] = {}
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
        self,
        repo_url: str,
        *,
        user_id: int | None = None,
        reuse_existing: bool = True,
        additional_repositories: tuple[str, ...] = (),
    ) -> CreatedSession:
        """创建会话：只写库（拿 id + 关联仓库），工作区交给 ``ensure_runtime``。

        默认复用该用户现有的活跃会话；显式关闭复用可为同一仓库新建独立会话。

        **平台由仓库地址判定**（gitee.com / github.com），令牌取该平台在设置页
        「代码平台」那一栏配的那份（``Settings.token_for``，``.env`` 只是初始值）。
        令牌与 git 用户名在**建会话这一刻**写进库里，之后改配置不影响已有会话 ——
        跑着的会话不会中途换凭据。复用走库里记的那份（见 ``session_from_row``）。
        """
        platform, owner, repo = parse_repo_url(repo_url)
        user_runtime = await load_user_runtime_settings(
            self._settings, self._db, user_id
        )
        user_settings = settings_for_user(self._settings, user_runtime)

        repo_spec = RepoSpec(
            platform=platform,
            owner=owner,
            repo=repo,
            token=user_settings.token_for(platform),
            git_username=user_settings.username_for(platform),
        )
        if self._settings.verify_repo_access:
            await verify_repo_access(user_settings, repo_spec)

        extra = []
        identities = {(platform.value, owner.lower(), repo.lower())}
        for url in additional_repositories:
            spec = repository_spec(user_settings, url)
            identity = (spec.platform.value, spec.owner.lower(), spec.repo.lower())
            if identity in identities:
                raise ValueError("同一个会话不能重复绑定仓库。")
            if self._settings.verify_repo_access:
                await verify_repo_access(user_settings, spec)
            identities.add(identity)
            extra.append(spec)

        async with self._db.session() as db:
            # 先拿锁再查：两个并发请求（双击、两个标签页）否则会双双查空、各建一个会话
            await dao.lock_repo(
                db,
                owner=owner,
                name=repo,
                user_id=user_id,
                platform=platform.value,
            )
            existing = await dao.find_active_session_by_repo(
                db,
                owner=owner,
                name=repo,
                user_id=user_id,
                platform=platform.value,
            ) if reuse_existing and not extra else None
            if existing is not None:
                row, stored = existing
                logger.info(
                    "仓库已有活跃会话，直接复用：public_id=%s", row.public_id
                )
                return CreatedSession(
                    session=self.session_from_row(
                        public_id=str(row.public_id),
                        db_id=row.id,
                        repo_url=stored.url,
                        owner=stored.owner,
                        name=stored.name,
                        gitee_token=row.gitee_token,
                        gitee_username=row.gitee_username,
                        git_platform=row.git_platform,
                        user_id=getattr(row, "user_id", None),
                        runtime_settings=user_runtime,
                        status=row.status,
                        credential_version=row.credential_version,
                        session_version=row.session_version,
                    ),
                    reused=True,
                    workspace_status=row.workspace_status,
                )

            public_id = uuid4()

            row = await dao.create_session(
                db,
                public_id=public_id,
                gitee_token=repo_spec.token or None,
                gitee_username=repo_spec.git_username,
                git_platform=repo_spec.platform.value,
                user_id=user_id,
            )
            await dao.create_repository(
                # 存用户给的原地址（代码面板按它 clone；不在这里改写他的输入）
                db,
                session_id=row.id,
                owner=owner,
                name=repo,
                url=repo_url,
                platform=platform.value,
            )
            db_id = row.id
            for spec in extra:
                await add_binding(
                    db, session_id=db_id, platform=spec.platform.value, owner=spec.owner,
                    name=spec.repo, url=spec.web_url,
                )
        logger.info("会话已落库：public_id=%s db_id=%s", public_id, db_id)
        return CreatedSession(
            session=Session(
                public_id=str(public_id),
                db_id=db_id,
                user_id=user_id,
                repo=repo_spec,
                repo_url=repo_url,
                runtime_settings=user_runtime,
            ),
            reused=False,
            # 新建的会话下一步就进 provisioning（路由随即 start_provisioning）
            workspace_status=WORKSPACE_PROVISIONING,
        )

    @staticmethod
    def thread_id(session: Session) -> str:
        """会话的 checkpoint thread_id。"""
        return session.public_id

    @staticmethod
    def session_from_row(
        *,
        public_id: str,
        db_id: int,
        repo_url: str,
        owner: str,
        name: str,
        gitee_token: str | None,
        gitee_username: str | None,
        git_platform: str | None = None,
        user_id: int | None = None,
        runtime_settings: UserRuntimeSettings | None = None,
        status: str = "active",
        credential_version: int = 0,
        session_version: int = 0,
    ) -> Session:
        """由库里的行组装会话描述。

        凭据原样取库里存的那份、**不回落配置**：建会话时已经在库里记下当时生效的
        token 与用户名（见 ``create_session``），回落反而会让旧会话用上后来换过的令牌。
        ``git_platform`` 认不出（老行）按 Gitee。
        """
        return Session(
            public_id=public_id,
            db_id=db_id,
            user_id=user_id,
            repo=RepoSpec(
                platform=Platform.of(git_platform),
                owner=owner,
                repo=name,
                token=gitee_token or "",
                git_username=gitee_username or "",
            ),
            repo_url=repo_url,
            runtime_settings=runtime_settings,
            status=status,
            credential_version=int(credential_version or 0),
            session_version=int(session_version or 0),
        )

    # -- 工作区（异步建，用前等）-------------------------------------------
    def start_provisioning(self, session: Session) -> None:
        """后台开始建工作区，不等结果（``POST /sessions`` 用）。"""
        self._pending_for(session)

    async def ensure_runtime(self, session: Session) -> SessionRuntime:
        """取会话的工作区运行时；没有就建（并等它建好）。

        已有运行时直接返回。否则合流到在飞的构建上；**失败会重建一次**（首次多是
        OpenSandbox 侧瞬时故障），仍失败才抛 ``WorkspaceError`` —— 「重试」的语义只
        在这一处，构建任务自身不重试，避免对着挂掉的基础设施猛敲。
        """
        public_id = session.public_id
        runtime = self._runtimes.get(public_id)
        if runtime is not None:
            # 轮首续期：用户隔一阵回来时先把沙箱寿命续上（按 SANDBOX_RENEW_INTERVAL_SECONDS
            # 节流，失败只记日志）。运行中那一侧由代理在每次沙箱调用前兜住 —— 一轮可能跑很久，
            # 只靠这一处续期不够（见 ``sandbox/proxy.py::_maybe_renew``）。
            await runtime.sandbox.renew_if_due()
            if runtime.credential_version < session.credential_version:
                try:
                    await self._refresh_sandbox_credentials(session, runtime)
                except Exception:
                    logger.exception(
                        "沙箱凭据原地刷新失败，转为重建：public_id=%s", public_id
                    )
                    await self._destroy_quietly_proxy(runtime.sandbox)
                    self._runtimes.pop(public_id, None)
                    runtime = None
            if runtime is not None:
                return runtime

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _ENSURE_TIMEOUT_SECONDS
        error: Exception | None = None
        for _ in range(2):  # 首次 + 重试一次
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            pending = self._pending_for(session)
            try:
                # shield：超时只放弃等待，任务继续跑（它会自己回收建出来的容器）；
                # 直接 wait_for 会在超时时 cancel 任务，正好是软取消要避免的那件事。
                runtime = await asyncio.wait_for(
                    asyncio.shield(pending.task), timeout=remaining
                )
            except TimeoutError:
                error = WorkspaceError("代码工作区创建超时")
            except WorkspaceError as exc:
                error = exc
            else:
                self._runtimes[public_id] = runtime
                return runtime
            self._abandon(pending)
        raise error or WorkspaceError("代码工作区创建失败")

    async def capture_restart_recovery(self, session: Session) -> str | None:
        """Persist uncommitted workspace work before a graceful process restart.

        The volume remains the source of truth. This snapshot lives inside ``.git`` so
        it neither dirties the worktree nor changes branch history; it gives operators
        an auditable patch/status copy if a later sandbox rebuild loses the volume.
        """
        runtime = self._runtimes.get(session.public_id)
        if runtime is None:
            return None
        repo_dir = (
            f"{self._settings.sandbox_project_dir.rstrip('/')}/{session.repo.repo}"
        )
        command = f"""set -eu
repo_dir={shlex.quote(repo_dir)}
cd "$repo_dir"
if [ -z "$(git status --porcelain)" ]; then
  echo "__HARNESS_RECOVERY_CLEAN__"
  exit 0
fi
recovery_dir=.git/harness-recovery
mkdir -p "$recovery_dir"
stamp=$(date -u +%Y%m%dT%H%M%SZ)-$$
git status --porcelain=v1 > "$recovery_dir/$stamp.status"
git diff --binary > "$recovery_dir/$stamp.unstaged.patch"
git diff --cached --binary > "$recovery_dir/$stamp.staged.patch"
git rev-parse HEAD > "$recovery_dir/$stamp.head"
echo "__HARNESS_RECOVERY_SAVED__ $recovery_dir/$stamp"
"""
        try:
            result = await runtime.sandbox.run(
                command,
                timeout=timedelta(seconds=30),
            )
        except Exception:
            logger.exception(
                "重启前保存工作区快照失败：public_id=%s", session.public_id
            )
            return None
        if not result.ok:
            logger.warning(
                "重启前保存工作区快照失败：public_id=%s %s",
                session.public_id,
                result.stderr or result.text,
            )
            return None
        if "__HARNESS_RECOVERY_SAVED__" in result.text:
            logger.info(
                "重启前已保存工作区快照：public_id=%s %s",
                session.public_id,
                result.text.strip(),
            )
            return result.text.strip()
        return None

    async def prepare_plan_execution(
        self, session: Session, runtime: SessionRuntime, plan_id: int,
        *, expected_binding: int | None = None, delivery_only: bool = False,
        resume_approval: bool = False,
    ) -> tuple[Session, SessionRuntime]:
        """Scope this turn, not the session's cached runtime, to one worktree."""
        async with self._db.session() as db:
            plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if plan is None:
                raise ValueError("未找到当前会话的方案，无法绑定工作区。")
            stages = await list_repository_stages(db, session_id=session.db_id, plan_id=plan_id)
            if delivery_only:
                if plan.status not in {"pending", "executing", "done", "failed"}:
                    raise ValueError("该方案尚未确认，不能交付。")
                candidates = [
                    stage.binding for stage in stages
                    if (expected_binding is None or stage.binding.id == expected_binding)
                    and (expected_binding is not None or not stage.delivered)
                    and await db.get(PlanCheckout, (plan_id, stage.binding.id)) is not None
                ]
                if len(candidates) != 1:
                    raise ValueError("无法确定要交付的方案仓库，请明确指定仓库。")
                expected_binding = candidates[0].id
            if expected_binding is not None:
                if stages and not (delivery_only or resume_approval):
                    stage = next_repository_stage(stages)
                    if stage is None or stage.binding.id != expected_binding:
                        raise ValueError("指定仓库不在本方案当前可执行的阶段。")
                binding = next((stage.binding for stage in stages if stage.binding.id == expected_binding), None)
                # Compatibility for an older approval without structured steps.
                if binding is None and not stages:
                    bindings = await list_bindings(db, session.db_id)
                    binding = next((b for b in bindings if b.id == expected_binding), None)
            elif stages:
                stage = next_repository_stage(stages)
                if stage is None:
                    raise ValueError("方案涉及的仓库均已验收并登记 PR，请查看交付汇总。")
                binding = stage.binding
            else:
                bindings = await list_bindings(db, session.db_id)
                binding = bindings[0] if len(bindings) == 1 else None
            if binding is None:
                raise ValueError("方案目标仓库不存在或已变化，拒绝使用其他工作区。")
            pinned = await db.get(PlanCheckout, (plan_id, binding.id))

        platform, owner, name = parse_repo_url(binding.url)
        if platform != session.repo.platform:
            raise ValueError("当前沙箱还不支持切换 Git 平台凭据，未启动方案执行。")
        repo = replace(session.repo, owner=owner, repo=name)
        worktree = PlanWorktree(
            PurePosixPath(self._settings.sandbox_project_dir), plan_id, binding.id,
        )
        base = await runtime.sandbox.run(
            repository_command(worktree, repo.web_url, primary_branch=pinned.base_ref if pinned else ""),
            timeout=timedelta(seconds=180),
        )
        lines = (base.stdout or "").splitlines()
        if base.exit_code != 0 or len(lines) != 2:
            raise ValueError("无法核验方案仓库和目标分支，请检查仓库权限及工作区。")
        base_ref, base_commit = lines
        if pinned is not None and (pinned.base_ref, pinned.base_commit) != (base_ref, base_commit):
            raise ValueError(f"方案 #{plan_id} 的目标分支 {pinned.base_ref} 已变更，请复核基线后再继续。")
        command = worktree.ensure_command(base_commit, require_existing=delivery_only or resume_approval)
        if pinned is None:
            async with self._db.session() as db:
                db.add(PlanCheckout(
                    plan_id=plan_id, session_repo_id=binding.id, base_ref=base_ref,
                    base_commit=base_commit,
                ))
        checked = await runtime.sandbox.run(command, timeout=timedelta(seconds=120))
        if checked.exit_code != 0:
            raise ValueError("无法创建或验证方案 worktree。")
        repo_dir = worktree.checkout.as_posix()
        backend = build_composite_backend(
            OpenSandboxBackend(runtime.sandbox, safety=self._safety, cwd=repo_dir),
            self._store, self._settings.memories_prefix,
        )
        return replace(session, repo=repo, repo_url=binding.url), replace(
            runtime, backend=backend, repo_dir=repo_dir, plan_id=plan_id,
            session_repo_id=binding.id, branch=worktree.branch, base_ref=base_ref,
        )

    async def prepare_repository_execution(
        self, session: Session, runtime: SessionRuntime, *, binding_id: int,
    ) -> tuple[Session, SessionRuntime]:
        async with self._db.session() as db:
            bindings = await list_bindings(db, session.db_id)
        binding = next((item for item in bindings if item.id == binding_id), None)
        if binding is None:
            raise ValueError("目标仓库未绑定到本会话。")
        platform, owner, name = parse_repo_url(binding.url)
        if platform != session.repo.platform:
            raise ValueError("当前工作区不支持切换 Git 平台凭据。")
        repo = replace(session.repo, owner=owner, repo=name)
        root = PurePosixPath(self._settings.sandbox_project_dir)
        if repo.full_name.casefold() == session.repo.full_name.casefold():
            repo_dir = (root / session.repo.repo).as_posix()
            backend = runtime.backend
        else:
            directory = root / "repos" / f"repo-{binding.id}"
            result = await runtime.sandbox.run(
                repository_checkout_command(directory, repo.web_url),
                timeout=timedelta(seconds=180),
            )
            if result.exit_code != 0:
                raise ValueError("无法准备目标仓库，请检查仓库权限及工作区。")
            repo_dir = directory.as_posix()
            backend = build_composite_backend(
                OpenSandboxBackend(runtime.sandbox, safety=self._safety, cwd=repo_dir),
                self._store, self._settings.memories_prefix,
            )
        return replace(session, repo=repo, repo_url=binding.url), replace(
            runtime, repo_dir=repo_dir, backend=backend, session_repo_id=binding.id,
        )

    async def prepare_pull_execution(
        self, session: Session, runtime: SessionRuntime, *, number: int, binding_id: int | None,
        requirement: str,
    ) -> tuple[Session, SessionRuntime]:
        from ai_coding_harness.server.pr_workspace import pull_head, pull_refs, sync_pull_workspace
        from ai_coding_harness.server.pull_tracking import PullTracker
        from ai_coding_harness.tools.git import build_git_client
        from ai_coding_harness.tools.pr_client import PrLookupError

        async with self._db.session() as db:
            bindings = await list_bindings(db, session.db_id)
        if binding_id is None and len(bindings) == 1:
            binding_id = bindings[0].id
        binding = next((item for item in bindings if item.id == binding_id), None)
        if binding is None or session.user_id is None:
            raise ValueError("请先明确要续接 PR 的本会话仓库。")
        platform, owner, name = parse_repo_url(binding.url)
        if platform != session.repo.platform:
            raise ValueError("当前工作区不支持切换 Git 平台凭据。")
        repo = replace(session.repo, owner=owner, repo=name)
        settings = self.settings_for(session)
        tracker = PullTracker(settings, self._db, repo, session.db_id, build_git_client(settings, repo))
        try:
            raw, pull = await tracker.lookup(number)
        except PrLookupError as exc:
            raise ValueError(str(exc)) from exc
        refs = pull_refs(raw)
        head = raw.get("head") or {}
        head_repo = head.get("repo") or {} if isinstance(head, dict) else {}
        head_full_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
        if isinstance(head_full_name, str) and head_full_name.casefold() != repo.full_name.casefold():
            raise ValueError(f"PR #{number} 来自其他仓库，不能用当前仓库凭据直接续接。")
        if pull.state != "open" or not refs or refs["base"] == refs["head"] or not pull_head(raw)[1]:
            raise ValueError(f"PR #{number} 不可续接，或缺少可信的分支和提交信息。")
        directory = (
            PurePosixPath(settings.sandbox_project_dir) / "pulls"
            / f"repo-{binding.id}" / f"pr-{number}"
        ).as_posix()
        sync = await sync_pull_workspace(
            runtime, repo_url=repo.web_url, repo_dir=directory, pull=raw, verify_origin=True,
        )
        if not sync.ok:
            raise ValueError(sync.message)
        scope = dao.WorkTaskScope(
            session.user_id, platform.value, owner, name, session_id=session.db_id,
            pull_request_id=pull.id,
        )
        async with self._db.session() as db:
            candidates = await dao.active_work_tasks(db, scope=scope)
            if len(candidates) > 1:
                raise ValueError(f"PR #{number} 关联了多个活跃任务，请先核对任务。")
            if not candidates:
                await dao.create_work_task(
                    db, scope=scope, title=pull.title or f"PR #{number}",
                    requirement_summary=requirement, base_ref=refs["base"], branch=refs["head"],
                    pull_request_id=pull.id, status="pr_open",
                )
            elif (candidates[0].branch, candidates[0].base_ref) != (refs["head"], refs["base"]):
                raise ValueError("PR 分支已发生变化，请核对后重试。")
        backend = build_composite_backend(
            OpenSandboxBackend(runtime.sandbox, safety=self._safety, cwd=directory),
            self._store, self._settings.memories_prefix,
        )
        return replace(session, repo=repo, repo_url=binding.url), replace(
            runtime, backend=backend, repo_dir=directory, session_repo_id=binding.id,
            branch=refs["head"], base_ref=refs["base"], pull_request_id=pull.id,
        )

    def plan_close_graph(self, session: Session) -> CompiledStateGraph:
        """Run deletePlan independently of an execution suspended at a Git tool."""
        ctx = PlanContext(session.db_id, session.repo.owner, session.repo.repo)
        tool = next(tool for tool in build_plan_tools(self._db, ctx) if tool.name == "deletePlan")
        graph = StateGraph(MessagesState)
        graph.add_node("delete_plan", ToolNode([tool]))
        graph.add_edge(START, "delete_plan")
        graph.add_edge("delete_plan", END)
        return graph.compile(checkpointer=self._checkpointer)

    def get_agent(
        self, runtime: SessionRuntime, session: Session, profile: AgentProfile
    ) -> CompiledStateGraph:
        """构建本会话的主智能体 —— **每次现建，不缓存**。

        工具与子智能体按本轮意图装配。Plan 直接使用规划模型和工具，Coding 与审查按角色委派。
        thread 与 checkpointer 按会话共享，跨轮对话连续。

        **为什么不缓存**（2026-10-14 用户口径）：模型与上下文窗口是建实例时读的，缓存住之后
        在设置页改完要重启才生效。每轮现建的代价是一次装配（毫秒级），换来的是「改完立刻生效」。
        """
        settings = self.settings_for(session)
        plan_repo_dir = getattr(runtime, "repo_dir", None)
        user_id = getattr(session, "user_id", None)
        is_skill_creator = profile.form == SKILL_CREATOR_FORM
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
                repo_dir=plan_repo_dir or f"{settings.sandbox_project_dir.rstrip('/')}/{session.repo.repo}",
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

        multi_repository = not is_skill_creator and len(getattr(session, "repositories", ())) > 1
        needs_repository = multi_repository and getattr(runtime, "session_repo_id", None) is None
        middleware_context = MiddlewareContext(
            needs_repository=needs_repository,
            settings=settings,
            repo=None if is_skill_creator else session.repo,
            backend=runtime.backend,
            safety=None if is_skill_creator else self._safety,
            git_approval=git_approval,
            project_root_override=plan_repo_dir,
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

        plan_ctx = (
            PlanContext(
                session_db_id=session.db_id,
                owner=session.repo.owner,
                repo=session.repo.repo,
                max_step_retries=settings.plan_step_max_retries,
            )
            if not is_skill_creator else None
        )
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
            session.repo,
            runtime.backend,
            form=profile.form,
            review_only=profile.review_only,
            repo_dir_override=plan_repo_dir,
            database=self._db,
            plan_ctx=plan_ctx,
            audit_thread_id=SessionManager.thread_id(session),
            audit_checkpointer=self._checkpointer,
            temporary_credentials=getattr(self, "_temporary_credentials", None),
            needs_repository=needs_repository,
            multi_repository=multi_repository,
            user_id=user_id,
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
                session_repo_id=getattr(runtime, "session_repo_id", None),
                temporary_credentials=temporary_credentials,
                cwd=plan_repo_dir or f"{settings.sandbox_project_dir.rstrip('/')}/{session.repo.repo}",
            ))
            if temporary_credentials is not None and profile.form == ORCHESTRATE_FORM and not profile.review_only:
                main_tools.append(build_invalidate_task_env_tool(
                    database=self._db, session_id=session.db_id, user_id=user_id,
                    session_repo_id=getattr(runtime, "session_repo_id", None),
                    temporary_credentials=temporary_credentials,
                ))
        subagents = build_subagents(
            tools_by_role={
                role: build_subagent_tools(
                    role, settings, self._web_search, self._fetch_url,
                    session.repo, self._db, plan_ctx, runtime.backend,
                    review_only=profile.review_only,
                    repo_dir_override=plan_repo_dir,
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
                f"\n本轮唯一可写 Git 工作区：{plan_repo_dir}。"
                "不要切换到其他目录、仓库或分支；Git 任务与 PR 必须使用本轮绑定的工作区。"
                if plan_repo_dir else
                "\n本会话有多个仓库。本轮尚未选定仓库。规划时可列出仓库并给步骤指定归属；"
                "需要操作仓库时，先明确目标并用 openWorkTask 绑定；仅查看仓库时只传仓库 ID，不传方案或 PR。" if needs_repository else ""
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
        pending.task.add_done_callback(self._on_build_done)
        self._pending[session.public_id] = pending
        return pending

    def _on_build_done(self, task: asyncio.Task[SessionRuntime]) -> None:
        """构建结束后：清掉在飞记录、把建成的运行时收进缓存、消费掉没人 await 的异常。

        没人 await 的情况是常态：``POST /sessions`` 起了构建就不管了，调用方只靠
        ``GET /sessions/{id}`` 看状态。不消费异常会让 asyncio 在任务被回收时打
        「exception was never retrieved」。

        **收进缓存这一步必须在这里做**：后台建成的运行时若没人接，容器虽在、库里也有
        ``sandbox_id``，但 ``_runtimes`` 里没有，下一次 ``ensure_runtime`` 会当成本进程
        没建过而重走一遍 ``reconnect`` —— 实测那趟要 6~7s，等于白建一次。
        """
        pending: _Pending | None = None
        for public_id, record in list(self._pending.items()):
            if record.task is task:
                del self._pending[public_id]
                pending = record
                break

        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.info("工作区构建未成功（详情见 _build_runtime 的日志）")
            return
        if pending is None or pending.cancelled:
            # 等待方已放弃（超时/删会话）：容器由构建任务自己回收，收进缓存等于留个死句柄
            return
        if pending.public_id not in self._runtimes:
            self._runtimes[pending.public_id] = task.result()

    def _abandon(self, pending: _Pending) -> None:
        """放弃等待一次构建（超时/失败）：置软取消标志并让位给下一次重试。"""
        pending.cancelled = True
        if self._pending.get(pending.public_id) is pending:
            del self._pending[pending.public_id]

    async def _build_runtime(
        self, session: Session, pending: _Pending
    ) -> SessionRuntime:
        """建工作区并落库状态；失败时把原因写进 ``workspace_error``。

        失败一律转成 ``WorkspaceError``：重试判定只认这一种，provider 抛什么类型的
        异常都要落到「重建一次、仍失败就报固定措辞」这条路上，而不是穿成 500。
        """
        try:
            runtime = await self._provision(session, pending)
        except WorkspaceError as exc:
            await self._mark(session, WORKSPACE_FAILED, error=str(exc))
            raise
        except Exception as exc:
            # 原始原因只进库（ops 看）与日志，对调用方统一成 WorkspaceError
            await self._mark(session, WORKSPACE_FAILED, error=str(exc))
            raise WorkspaceError(str(exc)) from exc
        await self._mark(session, WORKSPACE_READY, error=None)
        return runtime

    async def _provision(self, session: Session, pending: _Pending) -> SessionRuntime:
        await self._mark(session, WORKSPACE_PROVISIONING, error=None)
        async with self._db.session() as db:
            row = await dao.get_session(db, session.db_id)
            stored = row.sandbox_id if row is not None else None
            inherited_id = getattr(row, "workspace_id", None)
        workspace_id = str(inherited_id or session.public_id)
        volumes, volume_name, env = self._runtime_inputs(session, workspace_id=workspace_id)

        client = (
            await self._provider.reconnect(
                stored,
                session_id=workspace_id,
                env=env,
            )
            if stored
            else None
        )
        if client is not None:
            logger.info("工作区重连成功：public_id=%s sandbox=%s", session.public_id, client.id)
        else:
            client = await self._provider.create(
                volumes,
                env,
                session_id=workspace_id,
            )
            logger.info("工作区创建完成：public_id=%s sandbox=%s", session.public_id, client.id)

        if pending.cancelled:
            # 等待方已经放弃（删会话/超时）：这个容器刚建出来就没主了，就地回收
            await self._destroy_quietly(client)
            raise WorkspaceError("代码工作区创建已取消")

        try:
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
        except Exception:
            await self._destroy_quietly(client)
            raise

        # 回填 sandbox_id / 卷名：既是「下次优先重连」的依据，也是删会话时的回收线索
        async with self._db.session() as db:
            await dao.set_session_sandbox(
                db, session.db_id, sandbox_id=sandbox.id, workspace_volume=volume_name
            )
        logger.info("代码工作区就绪：public_id=%s sandbox=%s", session.public_id, sandbox.id)
        return SessionRuntime(
            sandbox=sandbox,
            backend=backend,
            credential_version=session.credential_version,
        )

    def _runtime_inputs(
        self, session: Session, *, workspace_id: str | None = None
    ) -> tuple[list[Any] | None, str | None, dict[str, str]]:
        """建/重连沙箱的入参：工作区卷（挂 public_id 名下，重建可复用）+ 环境变量。

        环境变量里带沙箱 git 凭据：git 经 GIT_ASKPASS 取（脚本由 provider 推入），令牌
        由 setup 脚本落到 .secrets；令牌与 git 用户名只在有 token 时注入。

        Maven 本地仓库另挂一个缓存卷（``/ai_coding/.m2``）：默认跨会话共享，让「每次构建
        都重新下依赖」变成最多只下一次（见 ``sandbox/volumes.py``）。
        """
        workspace_id = workspace_id or session.public_id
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
        env[self._settings.sandbox_git_token_env] = session.repo.token
        env[self._settings.sandbox_git_username_env] = session.repo.git_username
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
        self._pending.pop(public_id, None)

    async def _refresh_sandbox_credentials(
        self, session: Session, runtime: SessionRuntime
    ) -> None:
        """Refresh an existing sandbox without rebuilding it."""
        # Push current askpass/setup scripts first: after a service upgrade an already
        # running sandbox may still have the old username-via-env implementation.
        await self._provider.install_runtime_assets(runtime.sandbox)  # type: ignore[arg-type]
        result = await runtime.sandbox.run(
            self._settings.sandbox_setup_command,
            envs={
                self._settings.sandbox_git_token_env: session.repo.token,
                self._settings.sandbox_git_username_env: session.repo.git_username,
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
