"""将第三方中间件和已有工厂接入统一装配接口。"""

from __future__ import annotations

from langchain.agents.middleware import ModelRetryMiddleware, PIIMiddleware, ToolCallLimitMiddleware

from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.middleware.memory import (
    MemoryMiddleware,
    build_memory_middleware,
    memory_sections_for,
)
from ai_coding_harness.agent.middleware.summarization import (
    HarnessSummarizationMiddleware,
    build_summarization,
)
from ai_coding_harness.agent.model_errors import is_retryable_model_error
from ai_coding_harness.agent.turn_context import current_turn
from ai_coding_harness.safety.credential_pii import build_credential_middleware, credential_terms


class ToolCallLimitAdapter(MiddlewareProvider):
    @classmethod
    def build(cls, context: MiddlewareContext) -> ToolCallLimitMiddleware:
        return ToolCallLimitMiddleware(
            run_limit=context.settings.agent_tool_call_limit, exit_behavior="end",
        )


class MemoryAdapter(MiddlewareProvider):
    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.runtime.backend is not None

    @classmethod
    def build(cls, context: MiddlewareContext) -> MemoryMiddleware:
        repo = context.session.repo
        service = context.services.repository_memory
        if repo is None:
            return MemoryMiddleware(
                backend=context.runtime.backend,
                path="",
                owner="",
                repo="",
                platform=None,
                sections=memory_sections_for(form=context.main_form, role=None if context.is_main else context.role),
                persist_migration=not context.planning_policy,
                dynamic=True,
                service=service, model_role=context.model_role,
                prefix=context.settings.memories_prefix,
                settings=context.settings,
            )
        return build_memory_middleware(
            context.settings,
            repo,
            context.runtime.backend,
            form=context.main_form,
            role=None if context.is_main else context.role,
            persist_migration=not context.planning_policy,
            dynamic=True,
            service=service, model_role=context.model_role,
        )


class CredentialPIIAdapter(MiddlewareProvider):
    @classmethod
    def build(cls, context: MiddlewareContext) -> PIIMiddleware:
        settings = context.settings
        if context.is_skill_creator:
            return build_credential_middleware(credential_terms(settings, None))

        def active_terms():
            turn = current_turn()
            if turn is None:
                return credential_terms(settings, context.session.repo)
            return turn.redact_terms(settings)

        return build_credential_middleware(active_terms)


class SummarizationAdapter(MiddlewareProvider):
    @classmethod
    def should_load(cls, context: MiddlewareContext) -> bool:
        return context.runtime.backend is not None and context.settings.context_summary_enabled

    @classmethod
    def build(cls, context: MiddlewareContext) -> HarnessSummarizationMiddleware | None:
        return build_summarization(
            context.model, context.runtime.backend, context.settings,
            agent=context.role, form=context.main_form,
            database=context.services.database, session=context.session,
        )


class ModelRetryAdapter(MiddlewareProvider):
    @classmethod
    def build(cls, context: MiddlewareContext) -> ModelRetryMiddleware:
        return ModelRetryMiddleware(
            max_retries=3, retry_on=is_retryable_model_error, on_failure="error",
        )
