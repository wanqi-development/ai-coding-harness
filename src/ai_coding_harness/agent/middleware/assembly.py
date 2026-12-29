"""Build the ordered project middleware stack for a single agent."""

from __future__ import annotations

from langchain.agents.middleware import AgentMiddleware

from ai_coding_harness.agent.middleware.adapters import (
    CredentialPIIAdapter,
    MemoryAdapter,
    ModelRetryAdapter,
    SummarizationAdapter,
    ToolCallLimitAdapter,
)
from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.middleware.coder_source import CoderSourceMiddleware
from ai_coding_harness.agent.middleware.context_inject import PromptContextMiddleware
from ai_coding_harness.agent.middleware.delegation_gate import DelegationGateMiddleware
from ai_coding_harness.agent.middleware.execution_audit import (
    ExecutionAuditMiddleware,
    ExecutionModelAuditMiddleware,
)
from ai_coding_harness.agent.middleware.fallback import FallbackMiddleware
from ai_coding_harness.agent.middleware.guard import LoopGuardMiddleware, ToolBudgetMiddleware
from ai_coding_harness.agent.middleware.logging import LoggingMiddleware
from ai_coding_harness.agent.middleware.read_guard import ReadGuardMiddleware
from ai_coding_harness.agent.middleware.reasoning_hygiene import ReasoningHistoryMiddleware
from ai_coding_harness.agent.middleware.redaction import (
    ModelRedactionMiddleware,
    RedactionMiddleware,
)
from ai_coding_harness.agent.middleware.role_skills import RoleSkillsMiddleware
from ai_coding_harness.agent.middleware.skill_sync import SkillSyncMiddleware
from ai_coding_harness.agent.middleware.skill_validation import SkillToolValidationMiddleware
from ai_coding_harness.agent.middleware.stream_usage import StreamUsageMiddleware
from ai_coding_harness.agent.middleware.todo_binding import (
    TodoBindingMiddleware,
    TodoUpdatesMiddleware,
)
from ai_coding_harness.agent.middleware.tool_integrity import (
    HistoryRepairMiddleware,
    ToolCallIdMiddleware,
)
from ai_coding_harness.agent.middleware.work_task_binding import WorkTaskBindingMiddleware
from ai_coding_harness.agent.profiles import (
    ORCHESTRATE_FORM,
    PLAN_FORM,
    QA_FORM,
    SKILL_CREATOR_FORM,
)
from ai_coding_harness.agent.tokens.recorder import logical_call

MiddlewareStack = tuple[type[MiddlewareProvider], ...]


class TokenObservationMiddleware(AgentMiddleware, MiddlewareProvider):
    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.settings.token_estimation_mode != "legacy"

    async def awrap_model_call(self, request, handler):
        with logical_call("agent"):
            return await handler(request)

# 先计入工具预算，再检查权限。读取和委派被拒绝时不计入重复调用。
_BOUNDARY: MiddlewareStack = (
    ExecutionAuditMiddleware,
    ToolCallLimitAdapter,
    ToolBudgetMiddleware,
    BoundaryMiddleware,
)

_CALLS: MiddlewareStack = (
    LoopGuardMiddleware,
    ToolCallIdMiddleware,
    PromptContextMiddleware,
    CredentialPIIAdapter,
    RedactionMiddleware,
    SkillToolValidationMiddleware,
    ModelRedactionMiddleware,
    SkillSyncMiddleware,
    HistoryRepairMiddleware,
    # 权限过滤后扩展原生工具，确保压缩预检与实际请求使用相同 schema。
    TodoBindingMiddleware,
    TodoUpdatesMiddleware,
    # 先注入角色技能，让压缩预算与模型请求使用同一份系统提示词。
    RoleSkillsMiddleware,
    TokenObservationMiddleware,
    # 备用模型复用已脱敏、已压缩的请求。
    SummarizationAdapter,
    FallbackMiddleware,
    ReasoningHistoryMiddleware,
    StreamUsageMiddleware,
    # 在选定模型后记录每条路由，同一模型的内部重试共用一条审计记录。
    ExecutionModelAuditMiddleware,
    # 工具日志只记录通过守卫的调用，模型日志覆盖整条重试链。
    LoggingMiddleware,
    ModelRetryAdapter,
)

_REPOSITORY_GUARDS: MiddlewareStack = (*_BOUNDARY, MemoryAdapter, ReadGuardMiddleware)

QA_STACK: MiddlewareStack = (*_REPOSITORY_GUARDS, *_CALLS)
PLAN_STACK: MiddlewareStack = (*_REPOSITORY_GUARDS, *_CALLS)
ORCHESTRATE_STACK: MiddlewareStack = (
    *_REPOSITORY_GUARDS, WorkTaskBindingMiddleware, DelegationGateMiddleware, CoderSourceMiddleware, *_CALLS,
)
SKILL_CREATOR_STACK: MiddlewareStack = (
    *_BOUNDARY, ReadGuardMiddleware, DelegationGateMiddleware, *_CALLS,
)

# Coding 统一编排实施与审查。
MIDDLEWARE_CONFIG: dict[str, MiddlewareStack] = {
    QA_FORM: QA_STACK,
    PLAN_FORM: PLAN_STACK,
    ORCHESTRATE_FORM: ORCHESTRATE_STACK,
    SKILL_CREATOR_FORM: SKILL_CREATOR_STACK,
}


def get_middleware(context: MiddlewareContext) -> list[AgentMiddleware]:
    """Create fresh middleware instances for the intent profile and agent role."""
    if not context.is_main and context.role not in context.profile.subagents:
        raise ValueError(f"Role {context.role!r} is not enabled for this agent profile")

    middleware: list[AgentMiddleware] = []
    for provider in MIDDLEWARE_CONFIG[context.profile.form]:
        if not provider.should_load(context):
            continue
        instance = provider.build(context)
        if instance is not None:
            middleware.append(instance)
    return middleware
