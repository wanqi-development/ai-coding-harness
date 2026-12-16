"""Build the ordered project middleware stack for a single agent."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from deepagents.backends.protocol import BackendProtocol
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRetryMiddleware,
    ToolCallLimitMiddleware,
)
from langchain_core.language_models.chat_models import BaseChatModel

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
from ai_coding_harness.agent.middleware.memory import build_memory_middleware
from ai_coding_harness.agent.middleware.plan_step_context import PlanStepContextMiddleware
from ai_coding_harness.agent.middleware.read_guard import ReadGuardMiddleware
from ai_coding_harness.agent.middleware.reasoning_hygiene import ReasoningHistoryMiddleware
from ai_coding_harness.agent.middleware.redaction import (
    ModelRedactionMiddleware,
    RedactionMiddleware,
)
from ai_coding_harness.agent.middleware.role_skills import RoleSkillsMiddleware, TurnSkills
from ai_coding_harness.agent.middleware.skill_authoring import SkillCreatorMiddleware
from ai_coding_harness.agent.middleware.skill_validation import SkillToolValidationMiddleware
from ai_coding_harness.agent.middleware.stream_usage import StreamUsageMiddleware
from ai_coding_harness.agent.middleware.summarization import build_summarization
from ai_coding_harness.agent.middleware.tool_integrity import (
    HistoryRepairMiddleware,
    ToolCallIdMiddleware,
)
from ai_coding_harness.agent.model_errors import is_retryable_model_error
from ai_coding_harness.agent.profiles import PLAN_FORM, QA_FORM, SKILL_CREATOR_FORM, AgentProfile
from ai_coding_harness.config import Settings
from ai_coding_harness.core.codeplatform import RepoSpec
from ai_coding_harness.infra.circuit import CircuitStore
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.safety.credential_pii import build_credential_middleware, credential_terms
from ai_coding_harness.safety.git_approval import GitApprovalContext
from ai_coding_harness.safety.permissions import CommandSafety
from ai_coding_harness.safety.policy import policy_for


@dataclass(frozen=True, slots=True)
class MiddlewareContext:
    settings: Settings
    repo: RepoSpec | None = None
    backend: BackendProtocol | None = None
    safety: CommandSafety | None = None
    git_approval: GitApprovalContext | None = None
    fallback_model_for: Callable[[str], BaseChatModel | None] | None = None
    circuit_store: CircuitStore | None = None
    skill_draft_root: str | None = None
    skill_import_root: str | None = None
    turn_skills: TurnSkills | None = None
    main_skill_role: str | None = None
    skill_authoring_sandbox: Any | None = None
    prepare_skill_workspace: Callable[[], Awaitable[None]] | None = None
    user_id: int | None = None
    project_root_override: str | None = None
    needs_repository: bool = False


def get_middleware(
    profile: AgentProfile,
    *,
    model: BaseChatModel,
    context: MiddlewareContext,
    role: str = MAIN_AGENT,
) -> list[AgentMiddleware]:
    """Create fresh middleware instances for the intent profile and agent role."""
    is_main = role == MAIN_AGENT
    if not is_main and role not in profile.subagents:
        raise ValueError(f"Role {role!r} is not enabled for this agent profile")

    settings = context.settings
    model_role = profile.form if is_main else role
    planning_policy = is_main and (profile.form == PLAN_FORM or profile.review_only)
    policy = policy_for(
        "planning" if planning_policy else model_role,
        settings,
        skill_draft_root=context.skill_draft_root,
        skill_import_root=context.skill_import_root,
        project_root_override=context.project_root_override,
    )
    if context.needs_repository:
        policy = replace(policy, writes_project=False, write_roots=(), hidden_tools=policy.hidden_tools | {
            "execute", "ls", "read_file", "glob", "grep", "edit_file", "write_file",
            "sync_repo_code", "getExecutionEnvironment", "read_repo_memory", "save_repo_memory",
            "getActiveWorkTask", "recordTaskSubmission", "updateWorkTask",
            "get_pr_info", "list_pr_comments", "create_pr", "comment_pr", "close_pr",
        })
    form = profile.form if is_main else None

    # The shared budget counts requests before the boundary can reject them.
    middleware: list[AgentMiddleware] = [
        ExecutionAuditMiddleware(actor=role),
        ToolCallLimitMiddleware(run_limit=settings.agent_tool_call_limit, exit_behavior="end"),
        ToolBudgetMiddleware(
            agent=role, limit=settings.turn_tool_call_limit, warning=settings.turn_tool_call_warning,
        ),
        BoundaryMiddleware(policy, context.safety, context.git_approval),
    ]
    if not context.needs_repository and context.repo is not None and context.backend is not None:
        middleware.append(
            build_memory_middleware(
                settings,
                context.repo,
                context.backend,
                form=form,
                role=None if is_main else role,
                persist_migration=not planning_policy,
            )
        )

    # Reads and delegations rejected by these guards do not count as repeated work.
    middleware.append(ReadGuardMiddleware())
    if is_main and profile.form not in (QA_FORM, PLAN_FORM):
        middleware.append(DelegationGateMiddleware())
    middleware.extend(
        [
            LoopGuardMiddleware(agent=role, settings=settings, repeats=settings.loop_guard_repeats),
            ToolCallIdMiddleware(),
            PromptContextMiddleware(is_main=is_main),
            build_credential_middleware(credential_terms(settings, context.repo)),
            RedactionMiddleware(),
            SkillToolValidationMiddleware(),
            ModelRedactionMiddleware(),
            HistoryRepairMiddleware(),
        ]
    )
    if role == "coder":
        middleware.append(PlanStepContextMiddleware())

    # Fallback retries reuse the redacted, compacted request.
    if context.backend is not None:
        summary = build_summarization(model, context.backend, settings, agent=role, form=form)
        if summary is not None:
            middleware.append(summary)
    if context.fallback_model_for is not None:
        fallback = context.fallback_model_for(model_role)
        if fallback is not None:
            middleware.append(
                FallbackMiddleware(
                    role=model_role,
                    agent=role,
                    fallback=fallback,
                    circuit_threshold=settings.fallback_circuit_threshold,
                    circuit_cooldown=settings.fallback_circuit_cooldown_seconds,
                    circuit=context.circuit_store,
                    user_id=context.user_id,
                )
            )
    middleware.extend(
        [
            ReasoningHistoryMiddleware(),
            StreamUsageMiddleware(agent=role),
            ExecutionModelAuditMiddleware(actor=role),
            # Keep tool logging inside the guards, and model logging around the retry chain.
            LoggingMiddleware(
                agent=role,
                arg_limit=settings.log_tool_arg_max,
                result_limit=settings.log_tool_result_max,
                delegation_result_limit=settings.log_delegation_result_max,
            ),
        ]
    )
    if context.turn_skills is not None and context.backend is not None:
        middleware.append(
            RoleSkillsMiddleware(
                context.backend, context.turn_skills,
                context.main_skill_role if is_main else role,
                prepare=is_main,
            )
        )
    if is_main and profile.form == SKILL_CREATOR_FORM and context.skill_authoring_sandbox:
        middleware.append(SkillCreatorMiddleware(
            context.skill_authoring_sandbox, context.prepare_skill_workspace,
        ))
    # Fallback and model logging receive one final outcome after this retry chain.
    middleware.append(ModelRetryMiddleware(
        max_retries=3, retry_on=is_retryable_model_error, on_failure="error",
    ))
    return middleware
