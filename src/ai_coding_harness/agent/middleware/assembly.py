"""Build the ordered project middleware stack for a single agent."""

from __future__ import annotations

from dataclasses import replace

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRetryMiddleware,
    ToolCallLimitMiddleware,
)

from ai_coding_harness.agent.middleware.base import MiddlewareContext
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
from ai_coding_harness.agent.middleware.role_skills import RoleSkillsMiddleware
from ai_coding_harness.agent.middleware.skill_validation import SkillToolValidationMiddleware
from ai_coding_harness.agent.middleware.stream_usage import StreamUsageMiddleware
from ai_coding_harness.agent.middleware.summarization import build_summarization
from ai_coding_harness.agent.middleware.tool_integrity import (
    HistoryRepairMiddleware,
    ToolCallIdMiddleware,
)
from ai_coding_harness.agent.model_errors import is_retryable_model_error
from ai_coding_harness.agent.profiles import PLAN_FORM, QA_FORM
from ai_coding_harness.constants.paths import draft_root, import_root
from ai_coding_harness.safety.credential_pii import build_credential_middleware, credential_terms
from ai_coding_harness.safety.git_approval import GitApprovalContext
from ai_coding_harness.safety.policy import policy_for
from ai_coding_harness.session.workspace import workspace_directory, workspace_task


def _build_boundary(context: MiddlewareContext) -> BoundaryMiddleware:
    session, runtime = context.session, context.runtime
    task = workspace_task(runtime)
    policy = policy_for(
        "planning" if context.planning_policy else context.model_role,
        context.settings,
        skill_draft_root=draft_root(session.public_id) if context.is_skill_creator else None,
        skill_import_root=import_root(session.public_id) if context.is_skill_creator else None,
        project_root_override=task.repo_dir if task else None,
    )
    if context.is_skill_creator:
        return BoundaryMiddleware(policy, None, None)
    if context.needs_repository:
        policy = replace(policy, writes_project=False, write_roots=(), hidden_tools=policy.hidden_tools | {
            "execute", "ls", "read_file", "glob", "grep", "edit_file", "write_file",
            "sync_repo_code", "getExecutionEnvironment", "read_repo_memory", "save_repo_memory",
            "getActiveWorkTask", "recordTaskSubmission", "updateWorkTask",
            "get_pr_info", "list_pr_comments", "create_pr", "comment_pr", "close_pr",
        })
    approval = GitApprovalContext(
        database=context.services.database,
        session_id=session.db_id,
        repo_dir=workspace_directory(context.settings, session, runtime),
        backend=runtime.backend,
    )
    return BoundaryMiddleware(policy, context.services.safety, approval)


def get_middleware(context: MiddlewareContext) -> list[AgentMiddleware]:
    """Create fresh middleware instances for the intent profile and agent role."""
    profile, role, is_main = context.profile, context.role, context.is_main
    if not is_main and role not in profile.subagents:
        raise ValueError(f"Role {role!r} is not enabled for this agent profile")

    settings = context.settings
    repo = None if context.is_skill_creator else context.session.repo
    backend = context.runtime.backend
    form = profile.form if is_main else None

    # The shared budget counts requests before the boundary can reject them.
    middleware: list[AgentMiddleware] = [
        ExecutionAuditMiddleware(actor=role),
        ToolCallLimitMiddleware(run_limit=settings.agent_tool_call_limit, exit_behavior="end"),
        ToolBudgetMiddleware(
            agent=role, limit=settings.turn_tool_call_limit, warning=settings.turn_tool_call_warning,
        ),
        _build_boundary(context),
    ]
    if not context.needs_repository and repo is not None and backend is not None:
        middleware.append(
            build_memory_middleware(
                settings,
                repo,
                backend,
                form=form,
                role=None if is_main else role,
                persist_migration=not context.planning_policy,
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
            build_credential_middleware(credential_terms(settings, repo)),
            RedactionMiddleware(),
            SkillToolValidationMiddleware(),
            ModelRedactionMiddleware(),
            HistoryRepairMiddleware(),
        ]
    )
    if role == "coder":
        middleware.append(PlanStepContextMiddleware())

    # Fallback retries reuse the redacted, compacted request.
    if backend is not None:
        summary = build_summarization(context.model, backend, settings, agent=role, form=form)
        if summary is not None:
            middleware.append(summary)
    fallback = context.services.fallback_model_for(context.model_role, context.session.user_id)
    if fallback is not None:
        middleware.append(
            FallbackMiddleware(
                role=context.model_role,
                agent=role,
                fallback=fallback,
                circuit_threshold=settings.fallback_circuit_threshold,
                circuit_cooldown=settings.fallback_circuit_cooldown_seconds,
                circuit=context.services.circuit_store,
                user_id=context.session.user_id,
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
    skill_role = context.skill_role
    if skill_role is not None and backend is not None:
        middleware.append(RoleSkillsMiddleware(backend, settings.sandbox_skills_dir, skill_role))
    # Fallback and model logging receive one final outcome after this retry chain.
    middleware.append(ModelRetryMiddleware(
        max_retries=3, retry_on=is_retryable_model_error, on_failure="error",
    ))
    return middleware
