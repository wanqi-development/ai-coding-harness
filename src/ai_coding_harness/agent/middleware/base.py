"""中间件装配所需的共享服务、单个智能体的上下文及构建接口。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from langchain.agents.middleware import AgentMiddleware

from ai_coding_harness.agent.profiles import PLAN_FORM, QA_FORM, SKILL_CREATOR_FORM, AgentProfile
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.session.workspace import Workspace, workspace_task

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel

    from ai_coding_harness.config import Settings
    from ai_coding_harness.db import Database
    from ai_coding_harness.infra.circuit import CircuitStore
    from ai_coding_harness.safety.permissions import CommandSafety
    from ai_coding_harness.server.repository_memory import RepositoryMemoryService
    from ai_coding_harness.session.context import Session
    from ai_coding_harness.session.sandbox_runtime import SandboxRuntime


@dataclass(frozen=True, slots=True)
class MiddlewareServices:
    """由 SessionManager 复用，查询模型时显式指定当前用户。"""

    database: Database
    safety: CommandSafety
    circuit_store: CircuitStore | None
    fallback_model_for: Callable[[str, int | None], BaseChatModel | None]
    repository_memory: RepositoryMemoryService | None = None


@dataclass(frozen=True, slots=True)
class MiddlewareContext:
    """每个角色独立装配，单轮执行状态仍由 TurnContext 管理。"""

    settings: Settings
    session: Session
    runtime: SandboxRuntime | Workspace
    profile: AgentProfile
    role: str
    model: BaseChatModel
    services: MiddlewareServices

    @property
    def is_main(self) -> bool:
        return self.role == MAIN_AGENT

    @property
    def model_role(self) -> str:
        return self.profile.form if self.is_main else self.role

    @property
    def main_form(self) -> str | None:
        return self.profile.form if self.is_main else None

    @property
    def is_skill_creator(self) -> bool:
        return self.profile.form == SKILL_CREATOR_FORM

    @property
    def skill_role(self) -> str | None:
        if self.is_skill_creator:
            return None
        return "planner" if self.model_role == PLAN_FORM else self.model_role

    @property
    def needs_repository(self) -> bool:
        if self.is_skill_creator or self.main_form == QA_FORM:
            return False
        task = workspace_task(self.runtime)
        return task is None or task.session_repo_id is None

    @property
    def planning_policy(self) -> bool:
        return self.is_main and self.profile.form == PLAN_FORM


class MiddlewareProvider:
    """无参中间件可直接使用默认构建方法，适配器自行实现 build。"""

    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return True

    @classmethod
    def build(cls, context: MiddlewareContext) -> AgentMiddleware | None:
        """仅在调用工厂后才能确定是否启用时，允许返回 None。"""
        if not issubclass(cls, AgentMiddleware):
            raise NotImplementedError(f"{cls.__name__} must implement build()")
        return cls()
