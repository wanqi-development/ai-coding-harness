"""仓库记忆加载 / 注入中间件。

模型调用前，按当前绑定按需初始化，按形态和角色选择主索引内容。

详情文档不默认注入：功能流程、时序图、接口和历史由智能体通过记忆工具按需读取。
注入只作用于本次模型调用，不写进对话历史与 checkpoint。没写过记忆的仓库不凭空造残篇。

目标分支记忆由 RepositoryMemoryService 统一发布。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from deepagents.backends.protocol import BackendProtocol
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import SystemMessage

from ai_coding_harness.agent.middleware.context_inject import now_stamp
from ai_coding_harness.agent.middleware.memory_sections import DIGEST_KEYS, digest
from ai_coding_harness.agent.middleware.repo_memory_pack import ensure_memory_pack
from ai_coding_harness.agent.profiles import (
    QA_FORM,
)
from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.backends.composite import memory_path
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import platform_label
from ai_coding_harness.tools.git import RepoSpec

logger = logging.getLogger(__name__)

#: 注入块的标题。模型靠它认出「记忆已经在上下文里了，别再读一遍」，``prompts.py``
#: 里那几处措辞认的也是「仓库记忆」这四个字。
#:
#: 标题里不冒充「刚按平台实况刷新」：中间件只读盘上那份；PR 实时状态由 server 层快照负责。
MEMORY_BLOCK_TITLE = "## 仓库记忆索引（详情按需加载）"


def _memory_block(path: str, text: str) -> str:
    """注入主索引；完整功能、接口、架构和历史文档不默认占用上下文。"""
    return (
        f"{MEMORY_BLOCK_TITLE}\n"
        f"下面是主索引 `{path}`。它只保留仓库基本信息、语义目录、压缩架构和记忆文档路径；"
        "功能流程、时序图、接口、数据模型、缺口和历史在子文档中。\n"
        "需要细节时直接根据「记忆目录」中的路径用 `read_repo_memory(path)` 定点加载；"
        "**主索引已经包含路径、摘要和关键词，不要盲目读取所有记忆文档**。\n\n"
        f"{text}"
    )


def _digest_block(path: str, text: str) -> str:
    """精简注入块：说清这是索引而不是完整知识库。"""
    return (
        f"{MEMORY_BLOCK_TITLE}\n"
        f"下面是主索引 `{path}` 的**按角色节选**。导航路径仍可直接用于 "
        "`read_repo_memory(path)`；需要功能流程、时序图或接口时按需加载。\n\n"
        f"{text}"
    )


class MemoryMiddleware(AgentMiddleware):
    """只读注入可信版本的仓库记忆。"""

    def __init__(
        self,
        *,
        backend: BackendProtocol,
        path: str,
        owner: str,
        repo: str,
        platform: object = None,
        sections: tuple[str, ...] | None = None,
        persist_migration: bool = True,
        dynamic: bool = False,
        prefix: str = "/memories/",
        settings: Settings | None = None,
        service=None,
        model_role: str = "orchestrate",
    ) -> None:
        self._service = service
        self._model_role = model_role
        self._backend = backend
        self._path = path
        self._owner = owner
        self._repo = repo
        #: 该会话仓库所在平台，用于注入日志文案。
        self._platform = platform
        #: 平台展示名（``Gitee`` / ``GitHub``）—— 只喂给日志与用户可见的文案，**不写死**：
        #: 同一个仓库换个平台，写死的那句话就全错了。
        self._label = platform_label(platform)
        #: 注入哪些节：``None`` ＝ 全文；空元组 ＝ **不注入**（reviewer）；
        #: 其余 ＝ 只注入这几节（见 ``memory_sections.digest``）。
        self._sections = sections
        self._persist_migration = persist_migration and not dynamic
        self._dynamic = dynamic
        self._prefix = prefix
        self._settings = settings
        #: 本轮要注入的记忆块；``abefore_agent`` 每轮覆盖一次，``None`` ＝ 没得注入。
        self._memory: str | None = None

    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """读一次盘上的记忆，留给 ``awrap_model_call`` 注入。"""
        return None

    def _block(self, text: str | None, *, path: str | None = None) -> str | None:
        """按 ``sections`` 决定注入全文、节选，还是不注入。"""
        if text is None:
            return None
        if self._sections is None:
            return _memory_block(path or self._path, text)
        part = digest(text, self._sections)
        return None if not part else _digest_block(path or self._path, part)

    async def _bound_memory(self, turn: TurnContext) -> str | None:
        repo = turn.session.repo
        binding = turn.session.target_binding
        if not repo or not binding:
            return None
        rid = binding.repository_id
        stale = False
        if self._service is not None:
            async with turn.memory_lock:
                if rid not in turn.memory_status:
                    turn.memory_status[rid] = await self._service.ensure_initialized(
                        turn.session, turn.runtime, self._model_role,
                    )
            status = turn.memory_status[rid]
            if status == "conflict":
                return "目标分支与共享仓库记忆基准不一致，请统一配置。本轮请直接核验代码。"
            if status not in {"ready", "stale"}:
                return "仓库记忆暂不可用。请直接核验代码，不要自行初始化或覆盖记忆。"
            stale = status == "stale" or rid in turn.memory_warnings
        path = memory_path(repo.platform.value, repo.owner, repo.repo, self._prefix)
        try:
            text, _changed = await ensure_memory_pack(
                turn.runtime.backend, index_path=path, owner=repo.owner, repo=repo.repo,
                now=now_stamp(), persist=self._persist_migration,
            )
        except Exception as exc:  # noqa: BLE001 - a store outage must not interrupt the main model
            logger.warning("memory_read repository=%s error=%s", rid, type(exc).__name__)
            turn.memory_status[rid] = "unavailable"
            return "仓库记忆读取失败，本轮请直接核验代码。"
        block = self._block(text, path=path)
        if not block:
            return "没有可用的仓库记忆，请直接核验代码。"
        if stale:
            return "仓库记忆刷新尚未成功，以下为同一目标分支的旧版，可能未覆盖最新合并。请直接核验相关代码。\n" + block
        return block

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """把记忆块追加到本次模型调用的系统消息，不写进对话历史或 checkpoint。"""
        memory = self._memory
        if self._dynamic:
            turn = getattr(request.runtime, "context", None)
            if not isinstance(turn, TurnContext):
                turn = current_turn()
            memory = None
            if isinstance(turn, TurnContext) and self._sections != ():
                if turn.workspace is not None and turn.session.repo is not None:
                    memory = await self._bound_memory(turn)
                elif turn.resources:
                    # A base clone and a task worktree share the repository memory.
                    sections = []
                    by_repository = {key[1]: key for key in turn.resources}
                    for key in by_repository.values():
                        with turn.use_resource(key):
                            if block := await self._bound_memory(turn):
                                sections.append(f"## {turn.session.target_binding.full_name}\n{block}")
                    memory = "\n\n".join(sections) or None
        if memory is None:
            return await handler(request)
        base = request.system_message
        parts = (base.text if base else "", memory)
        text = "\n\n".join(part for part in parts if part)
        return await handler(request.override(system_message=SystemMessage(content=text)))


def memory_sections_for(
    *, form: str | None, role: str | None = None
) -> tuple[str, ...] | None:
    """按形态 / 角色决定注入哪几节（2026-10-20 用户口径）。

    - ``qa``：完整主索引（仍是小型导航文件）；
    - ``reviewer`` 子智能体：**不注入**（审 diff + policies 就够）；
    - 其余（Coding 主控、planner / coder）：注入同样的主索引；
      功能、接口和历史详情按需加载。
    """
    if role == "reviewer":
        return ()
    if form == QA_FORM:
        return None
    return DIGEST_KEYS


def build_memory_middleware(
    settings: Settings,
    repo: RepoSpec,
    backend: BackendProtocol,
    form: str | None = None,
    role: str | None = None,
    persist_migration: bool = True,
    *,
    dynamic: bool = False,
    service=None,
    model_role: str = "orchestrate",
) -> MemoryMiddleware:
    """为已绑定工作区的智能体创建仓库记忆中间件，按形态和角色选择记忆章节。"""
    path = memory_path(
        repo.platform.value, repo.owner, repo.repo, settings.memories_prefix
    )
    sections = memory_sections_for(form=form, role=role)
    return MemoryMiddleware(
        backend=backend,
        path=path,
        owner=repo.owner,
        repo=repo.repo,
        platform=repo,
        sections=sections,
        persist_migration=persist_migration and role != "planner",
        prefix=settings.memories_prefix,
        settings=settings,
        dynamic=dynamic,
        service=service, model_role=model_role,
    )
