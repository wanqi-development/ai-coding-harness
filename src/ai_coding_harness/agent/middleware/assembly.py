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
from ai_coding_harness.agent.middleware.context_inject import PromptContextMiddleware
from ai_coding_harness.agent.middleware.delegation_gate import DelegationGateMiddleware
from ai_coding_harness.agent.middleware.execution_audit import (
    ExecutionAuditMiddleware,
    ExecutionModelAuditMiddleware,
)
from ai_coding_harness.agent.middleware.fallback import FallbackMiddleware
from ai_coding_harness.agent.middleware.guard import LoopGuardMiddleware, ToolBudgetMiddleware
from ai_coding_harness.agent.middleware.logging import LoggingMiddleware
from ai_coding_harness.agent.middleware.plan_step_context import PlanStepContextMiddleware
from ai_coding_harness.agent.middleware.read_guard import ReadGuardMiddleware
from ai_coding_harness.agent.middleware.reasoning_hygiene import ReasoningHistoryMiddleware
from ai_coding_harness.agent.middleware.redaction import (
    ModelRedactionMiddleware,
    RedactionMiddleware,
)
from ai_coding_harness.agent.middleware.role_skills import RoleSkillsMiddleware
from ai_coding_harness.agent.middleware.skill_validation import SkillToolValidationMiddleware
from ai_coding_harness.agent.middleware.stream_usage import StreamUsageMiddleware
from ai_coding_harness.agent.middleware.tool_integrity import (
    HistoryRepairMiddleware,
    ToolCallIdMiddleware,
)

_PROVIDERS: tuple[type[MiddlewareProvider], ...] = (
    # Budget includes attempts rejected by the boundary.
    ExecutionAuditMiddleware,
    ToolCallLimitAdapter,
    ToolBudgetMiddleware,
    BoundaryMiddleware,
    MemoryAdapter,
    # Rejected reads and delegations do not count as repeated work.
    ReadGuardMiddleware,
    DelegationGateMiddleware,
    LoopGuardMiddleware,
    ToolCallIdMiddleware,
    PromptContextMiddleware,
    CredentialPIIAdapter,
    RedactionMiddleware,
    SkillToolValidationMiddleware,
    ModelRedactionMiddleware,
    HistoryRepairMiddleware,
    PlanStepContextMiddleware,
    # Fallback reuses the redacted, compacted request.
    SummarizationAdapter,
    FallbackMiddleware,
    ReasoningHistoryMiddleware,
    StreamUsageMiddleware,
    ExecutionModelAuditMiddleware,
    # Tool logging stays inside the guards. Model logging covers the full retry chain.
    LoggingMiddleware,
    RoleSkillsMiddleware,
    ModelRetryAdapter,
)


def get_middleware(context: MiddlewareContext) -> list[AgentMiddleware]:
    """Create fresh middleware instances for the intent profile and agent role."""
    if not context.is_main and context.role not in context.profile.subagents:
        raise ValueError(f"Role {context.role!r} is not enabled for this agent profile")

    middleware: list[AgentMiddleware] = []
    for provider in _PROVIDERS:
        if not provider.should_load(context):
            continue
        instance = provider.build(context)
        if instance is not None:
            middleware.append(instance)
    return middleware
