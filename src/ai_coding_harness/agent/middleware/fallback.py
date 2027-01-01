"""Route failed model calls to a backup and apply the primary model circuit breaker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar
from urllib.parse import urlsplit

from langchain.agents.middleware import (
    ExtendedModelResponse,
    ModelFallbackMiddleware,
    ModelRequest,
    ModelResponse,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.errors import GraphBubbleUp

from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.middleware.logging import model_log_route, model_name
from ai_coding_harness.agent.model_errors import is_retryable_model_error
from ai_coding_harness.infra.circuit import (
    PROBE_LEASE_SECONDS,
    CircuitDecision,
    CircuitStore,
    CircuitTicket,
    MemoryCircuitStore,
    Outcome,
)
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.context import get_redact_terms

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# 查降级走这个关键字：grep MODEL_FALLBACK logs/agent.log
FALLBACK_LOG_TAG = "MODEL_FALLBACK"
# 查熔断走这个关键字：grep MODEL_CIRCUIT logs/agent.log
CIRCUIT_LOG_TAG = "MODEL_CIRCUIT"

# 时钟留成模块级名字，单测替换它就能验「冷却到点放探针」而不用真等 60 秒
_now: Callable[[], float] = time.monotonic


def _supplier_error_parts(payload: Any) -> tuple[str, list[str]]:
    """Accept nested OpenAI errors, flattened gateway errors, and plain text."""
    if isinstance(payload, str):
        return payload.strip(), []
    if not isinstance(payload, dict):
        return "", []

    nested = payload.get("error")
    if isinstance(nested, dict):
        source = nested
    elif isinstance(nested, str):
        return nested.strip(), []
    else:
        source = payload

    detail = str(source.get("message") or source.get("detail") or "").strip()
    metadata = [
        f"{key}={source[key]}"
        for key in ("type", "param", "code")
        if source.get(key) not in (None, "")
    ]
    return detail, metadata


def _error_summary(exc: Exception | None) -> str:
    """异常摘要：类型 + 状态码 + 脱敏后的供应商 message。"""
    if exc is None:
        return "-"
    status = getattr(exc, "status_code", None)
    summary = f"{type(exc).__name__}/{status}" if isinstance(status, int) else type(exc).__name__
    detail, metadata = _supplier_error_parts(getattr(exc, "body", None))
    response = getattr(exc, "response", None)
    if not detail and response is not None:
        try:
            detail, metadata = _supplier_error_parts(response.json())
        except ValueError:
            detail, metadata = _supplier_error_parts(response.text)
    if detail:
        clean = redact(detail.replace(chr(10), " "), get_redact_terms())[:500]
        summary += f" detail={clean}"
        if metadata:
            summary += " " + " ".join(metadata)
    request_id = str(getattr(exc, "request_id", "") or "").strip()
    if request_id:
        summary += f" request_id={request_id}"
    return summary


_MEMORY_CIRCUITS = MemoryCircuitStore(lambda: _now())


def reset_circuits() -> None:
    _MEMORY_CIRCUITS.clear()


def _circuit_key(model: BaseChatModel, user_id: int | None) -> str:
    endpoint = (
        getattr(model, "openai_api_base", None) or getattr(model, "anthropic_api_url", None)
        or getattr(model, "base_url", None) or ""
    )
    parts = urlsplit(str(endpoint))
    identity = (
        user_id, getattr(model, "_llm_type", type(model).__name__),
        parts.scheme.lower(), parts.netloc.rsplit("@", 1)[-1].lower(),
        parts.path.rstrip("/"), model_name(model),
    )
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


class _PrimarySkipped(Exception):
    """熔断期内占位用的「假失败」：不进模型，只为让上游的兜底路径照常接手。

    它不会被记进 ``MODEL_FALLBACK`` —— 那条痕的 ``error=`` 要填真实原因，而这里压根
    没有发生过模型调用；该轮的路由由 ``MODEL_CIRCUIT state=open`` 那行负责交代。
    """


class FallbackMiddleware(ModelFallbackMiddleware, MiddlewareProvider):
    """Route primary failures to the backup, scoring only final primary outcomes."""

    @classmethod
    def build(cls, context: MiddlewareContext) -> FallbackMiddleware | None:
        # 工厂在读取配置时就会创建模型，每个角色只调用一次。
        user_id = context.session.user_id
        fallback = context.services.fallback_model_for(context.model_role, user_id)
        if fallback is None:
            return None
        return cls(
            role=context.model_role,
            agent=context.role,
            fallback=fallback,
            circuit_threshold=context.settings.fallback_circuit_threshold,
            circuit_cooldown=context.settings.fallback_circuit_cooldown_seconds,
            circuit=context.services.circuit_store,
            user_id=user_id,
        )

    def __init__(
        self,
        *,
        role: str,
        agent: str,
        fallback: BaseChatModel,
        circuit_threshold: int = 0,
        circuit_cooldown: float = 60.0,
        circuit: CircuitStore | None = None,
        user_id: int | None = None,
    ) -> None:
        """``fallback`` 是**兜底**模型（上游的首参语义就是「第一个兜底」）。

        ``circuit_threshold`` 为 0 即关掉熔断，退回「每轮都撞一次主导」的老行为
        （现有用例与不喜欢这层的人走这条）。

        ``circuit`` 是熔断状态的存取（默认模块级那份进程内实现；配了 Redis 时由装配处
        换成跨 worker 共享的那份）。
        """
        super().__init__(fallback)
        self.fallback = fallback
        self._role = role
        self._agent = agent
        self._router = ModelRouter(
            role=role, agent=agent, fallback=fallback, user_id=user_id, circuit=circuit,
            circuit_threshold=circuit_threshold, circuit_cooldown=circuit_cooldown,
        )

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        attempted_primary = False
        cause: Exception | None = None

        async def counted(request_: ModelRequest) -> ModelResponse:
            nonlocal attempted_primary, cause
            if not attempted_primary:
                attempted_primary = True
                try:
                    return await self._router.call_primary(request_.model, lambda: handler(request_))
                except Exception as exc:
                    cause = exc
                    raise
            # LangChain sanitizes the fallback request and preserves chat's existing error policy.
            return await self._router.call_backup(request.model, cause, lambda: handler(request_))

        return await super().awrap_model_call(request, counted)


class ModelRouter:
    """Share primary health across clients. Sticky routing belongs to one refresh only."""

    def __init__(
        self, *, role: str, agent: str, fallback: BaseChatModel, user_id: int | None,
        circuit: CircuitStore | None, circuit_threshold: int, circuit_cooldown: float,
        sticky: bool = False,
    ) -> None:
        self._role = role
        self._agent = agent
        self._user_id = user_id
        self.fallback = fallback
        self._fallback_name = model_name(fallback)
        self._threshold = circuit_threshold
        self._cooldown = circuit_cooldown
        self._circuit = circuit or _MEMORY_CIRCUITS
        self._sticky = sticky
        self._pinned = False

    async def call_backup(
        self, model: BaseChatModel, cause: Exception | None, call: Callable[[], Awaitable[_T]],
    ) -> _T:
        skipped = isinstance(cause, _PrimarySkipped)
        if not skipped:
            # Repository requests must not log provider messages containing source text.
            sensitive = self._sticky or self._agent == "repository_memory"
            error = type(cause).__name__ if sensitive else _error_summary(cause)
            logger.warning(
                "%s role=%s primary=%s fallback=%s error=%s",
                FALLBACK_LOG_TAG, self._role, model_name(model), self._fallback_name,
                error, extra={"agent": self._agent},
            )
        with model_log_route("备用模型", count_call=skipped):
            return await call()

    async def invoke(
        self, model: BaseChatModel, primary: Callable[[], Awaitable[_T]], backup: Callable[[], Awaitable[_T]],
    ) -> _T:
        """Direct calls have no retry middleware. Only transient failures permit a switch."""
        if self._pinned:
            with model_log_route("备用模型"):
                return await backup()
        try:
            return await self.call_primary(model, primary)
        except Exception as exc:
            if not isinstance(exc, _PrimarySkipped) and not is_retryable_model_error(exc):
                raise
            return await self.call_backup(model, exc, backup)

    async def call_primary(self, model: BaseChatModel, call: Callable[[], Awaitable[_T]]) -> _T:
        primary = model_name(model)
        ticket = None
        heartbeat = None
        if self._threshold > 0:
            decision = await self._circuit.acquire(
                _circuit_key(model, self._user_id),
                cooldown=self._cooldown,
                lease_seconds=PROBE_LEASE_SECONDS,
            )
            ticket = decision.ticket
            if ticket is None:
                self._pinned = self._sticky
                self._log_skip(primary, decision)
                raise _PrimarySkipped
            if ticket.probe_token:
                heartbeat = asyncio.create_task(self._renew_probe(ticket))

        outcome: Outcome = "ignored"
        try:
            # Another group may have switched while this call was awaiting Redis.
            if self._pinned:
                raise _PrimarySkipped
            with model_log_route("主模型"):
                result = await call()
            outcome = "success"
            return result
        except GraphBubbleUp:
            raise
        except Exception as exc:
            if is_retryable_model_error(exc):
                # Switch before awaiting completion of the circuit ticket or the backup.
                self._pinned = self._sticky
                outcome = "failure"
            raise
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if ticket is not None:
                transition = await self._circuit.complete(ticket, outcome, threshold=self._threshold)
                if transition is not None:
                    if transition.state == "closed":
                        logger.warning(
                            "%s role=%s primary=%s state=closed failures=0 probe=ok",
                            CIRCUIT_LOG_TAG, self._role, primary, extra={"agent": self._agent},
                        )
                    else:
                        logger.warning(
                            "%s role=%s primary=%s state=%s failures=%d cooldown=%gs",
                            CIRCUIT_LOG_TAG, self._role, primary, transition.state,
                            transition.failures, self._cooldown, extra={"agent": self._agent},
                        )

    async def _renew_probe(self, ticket: CircuitTicket) -> None:
        while True:
            await asyncio.sleep(PROBE_LEASE_SECONDS / 3)
            if not await self._circuit.renew(ticket, lease_seconds=PROBE_LEASE_SECONDS):
                return

    def _log_skip(self, primary: str, decision: CircuitDecision) -> None:
        logger.warning(
            "%s role=%s primary=%s state=open failures=%d age=%ds fallback=%s",
            CIRCUIT_LOG_TAG, self._role, primary, decision.failures, decision.age_seconds,
            self._fallback_name, extra={"agent": self._agent},
        )
