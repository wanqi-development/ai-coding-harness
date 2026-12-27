"""Record each tool or model attempt at the innermost middleware boundary."""

from __future__ import annotations

import logging
import time
import traceback
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from langchain.agents.middleware import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime
from langgraph.types import Command

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.turn_context import TurnAccounting, current_turn
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.observability.run_log import usage_numbers
from ai_coding_harness.observability.tool_audit_policy import PREFERENCE_TOOLS
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.context import get_configurable, get_redact_terms

logger = logging.getLogger(__name__)


_model_route: ContextVar[tuple[str, bool]] = ContextVar(
    "model_log_route", default=("主模型", True),
)


@contextmanager
def model_log_route(route: str, *, count_call: bool = True) -> Iterator[None]:
    """Tag an attempt and mark whether it starts a new logical model call."""
    token = _model_route.set((route, count_call))
    try:
        yield
    finally:
        _model_route.reset(token)


def current_model_route() -> str:
    return _model_route.get()[0]


def model_name(model: BaseChatModel) -> str:
    return str(
        getattr(model, "model_name", None) or getattr(model, "model", None) or type(model).__name__
    )


def brief(value: Any, limit: int) -> str:
    text = " ".join(str(value).splitlines())
    return text[:limit] + ("…" if len(text) > limit else "")


def _exception_details(exc: Exception, terms: tuple[str, ...]) -> tuple[str, str]:
    detail = redact(f"{type(exc).__name__}: {exc}", terms)
    stack = redact("".join(traceback.format_exception(exc)), terms)
    # Session log parsing is line-based; keep the chained traceback in one record.
    return detail, r"\n".join(stack.splitlines())


def _tool_messages(result: Any, call_id: str) -> list[ToolMessage]:
    if isinstance(result, ToolMessage):
        return [result]
    if isinstance(result, Command) and isinstance(result.update, dict):
        messages = result.update.get("messages")
        if isinstance(messages, ToolMessage):
            messages = [messages]
        if isinstance(messages, (list, tuple)):
            return [m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == call_id]
    if isinstance(result, (list, tuple)):
        return [m for item in result for m in _tool_messages(item, call_id)]
    return []


def log_turn_calls(accounting: TurnAccounting, *, interrupted: bool = False) -> None:
    """Log one summary for the outer turn, including delegated calls."""
    if accounting.calls_logged:
        return
    accounting.calls_logged = True
    counts = accounting.calls_by_role
    roles = sorted(counts, key=lambda role: (role != MAIN_AGENT, role))
    details = " · ".join(
        f"{role} 模型 {counts[role][0]} 次 / 工具 {counts[role][1]} 次" for role in roles
    )
    logger.info(
        "本轮调用汇总：模型 %d 次 · 工具 %d 次%s%s",
        sum(models for models, _ in counts.values()),
        sum(tools for _, tools in counts.values()),
        "（中断）" if interrupted else "",
        f" · {details}" if details else "",
        extra={"agent": MAIN_AGENT},
    )


class LoggingMiddleware(AgentMiddleware, MiddlewareProvider):
    """Log execution attempts; tool exceptions become replies, model exceptions propagate."""

    @classmethod
    def build(cls, context: MiddlewareContext) -> LoggingMiddleware:
        return cls(
            agent=context.role,
            arg_limit=context.settings.log_tool_arg_max,
            result_limit=context.settings.log_tool_result_max,
            delegation_result_limit=context.settings.log_delegation_result_max,
        )

    def __init__(
        self,
        *,
        agent: str,
        arg_limit: int,
        result_limit: int,
        delegation_result_limit: int | None = None,
    ) -> None:
        self.agent = agent or MAIN_AGENT
        self.arg_limit = arg_limit
        self.result_limit = result_limit
        self.delegation_result_limit = (
            result_limit if delegation_result_limit is None else delegation_result_limit
        )

    async def aafter_agent(self, state: dict, runtime: Runtime[Any]) -> None:
        if self.agent != MAIN_AGENT or not get_configurable("log_outer_turn_calls"):
            return
        turn = current_turn()
        if turn is not None:
            interrupted = turn.guard.aborted is not None
            log_turn_calls(turn.accounting, interrupted=interrupted)

    @staticmethod
    def _trace(request: ToolCallRequest, call_id: str) -> str:
        execution = request.runtime.execution_info
        config = request.runtime.config or {}
        parent = str(config.get("run_id") or getattr(execution, "task_id", "") or "-")
        return f"[run={call_id or '-'} parent={parent}] "

    @staticmethod
    def _safe(value: Any, limit: int, terms: tuple[str, ...]) -> str:
        # Redact before truncation so a credential straddling the limit is never leaked.
        return brief(redact(str(value), terms), limit)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        call = request.tool_call
        name = str(call.get("name") or "<unknown>")
        call_id = str(call.get("id") or request.runtime.tool_call_id or "")
        terms = get_redact_terms()
        private = name in PREFERENCE_TOOLS
        args = "<private>" if private else self._safe(call.get("args", {}), self.arg_limit, terms)
        limit = self.delegation_result_limit if name == "task" else self.result_limit
        started = time.perf_counter()
        turn = current_turn()
        if turn is not None:
            task_id = getattr(request.runtime.execution_info, "task_id", "")
            turn.accounting.count_tool(self.agent, call_id, task_id=task_id)

        def write(status: str, output: Any = "", *, stack: str = "") -> None:
            elapsed = (time.perf_counter() - started) * 1000
            try:
                summary = "<private>" if private else self._safe(output, limit, terms)
            except Exception:  # noqa: BLE001 -- logging must never fail the tool call
                summary = "<result unavailable>"
            logger.log(
                logging.ERROR if stack else logging.INFO,
                "%s工具完成 ← %s %.0fms status=%s call_id=%s 参数=%s 返回=%s%s",
                self._trace(request, call_id),
                name,
                elapsed,
                status,
                call_id or "-",
                args,
                summary,
                f" traceback={stack}" if stack else "",
                extra={"agent": self.agent},
            )

        try:
            result = await handler(request)
        except (GraphBubbleUp, TurnStop):
            raise
        except Exception as exc:  # noqa: BLE001 -- preserve sibling tool results
            detail, stack = (type(exc).__name__, "") if private else _exception_details(exc, terms)
            write("error", detail, stack=stack)
            return ToolMessage(
                content=f"工具 {call.get('name')} 执行失败：{detail}",
                name=name,
                tool_call_id=call_id,
                status="error",
            )

        messages = _tool_messages(result, call_id)
        status = "error" if any(message.status == "error" for message in messages) else "success"
        # Commands can contain unrelated state; only log the paired tool reply.
        output = messages[-1].content if messages else type(result).__name__
        write(status, output)
        return result

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        route, count_call = _model_route.get()
        turn = current_turn()
        if count_call and turn is not None:
            turn.accounting.count_model(self.agent)
        started = time.perf_counter()

        def write(
            elapsed: float, status: str, usage: tuple[int, int] | None = None, detail: str = ""
        ) -> None:
            inp, out = (f"{usage[0]} token", f"{usage[1]} token") if usage else ("未返回", "未返回")
            logger.log(
                logging.ERROR if detail else logging.INFO,
                "调用模型 %s, 耗时 %.0f ms, 输入 %s, 输出 %s, 路由=%s, 状态=%s%s",
                model_name(request.model),
                elapsed,
                inp,
                out,
                route,
                status,
                detail,
                extra={"agent": self.agent},
            )

        try:
            response = await handler(request)
        except (GraphBubbleUp, TurnStop):
            raise
        except Exception as exc:
            elapsed = (time.perf_counter() - started) * 1000
            terms = get_redact_terms()
            summary, stack = _exception_details(exc, terms)
            write(elapsed, "失败", detail=f", 异常={brief(summary, 500)}, traceback={stack}")
            raise

        elapsed = (time.perf_counter() - started) * 1000
        model_response = (
            response.model_response if isinstance(response, ExtendedModelResponse) else response
        )
        counts = [
            numbers
            for message in model_response.result
            if (numbers := usage_numbers(getattr(message, "usage_metadata", None))) is not None
        ]
        usage = (sum(n[0] for n in counts), sum(n[1] for n in counts)) if counts else None
        write(elapsed, "成功", usage)
        return response
