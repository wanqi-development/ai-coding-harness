"""Limit all tool attempts per turn, and repeated calls per role and effective input.

The total budget wraps even rejections from other middleware. The repeat guard
runs after role and tool boundaries; repeated calls still count across
interleaved commands and delegations to the same role. Build/test requests use
the current Git inputs so an edit followed by the same test counts separately.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.messages import SystemMessage, ToolMessage
from langgraph.types import Command

from ai_coding_harness.agent.guard_state import GuardState
from ai_coding_harness.agent.middleware.base import MiddlewareContext, MiddlewareProvider
from ai_coding_harness.agent.middleware.validation_input import (
    is_validation_command,
    validation_input_version,
)
from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.config import (
    DEFAULT_TURN_TOOL_CALL_LIMIT,
    DEFAULT_TURN_TOOL_CALL_WARNING,
    Settings,
)
from ai_coding_harness.observability.execution_audit import current_recorder
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.observability.tool_audit_policy import tool_failure_evidence
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.tools.context import get_redact_terms

logger = logging.getLogger(__name__)
_EXIT_CODE = re.compile(
    r"\n\[Command (?:succeeded|failed) with exit code (-?\d+)\]"
    r"(?:\n\[Output was truncated due to size limits\])?\s*\Z"
)
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _warning(name: str, count: int) -> str:
    return (
        f"`{name}` 本轮已经用同样的参数调用过 {count} 次（含这次），本次不再执行。"
        "请查看上一次实际结果，换个做法。当前输入未变时停止原样重发，并说明未完成项。"
    )


def _record_validation(state: GuardState, command: str, result: ToolMessage) -> None:
    content = _ANSI.sub("", result.text)
    exit_marker = _EXIT_CODE.search(content)
    if (
        exit_marker is None or result.status == "error"
        or content.startswith("命令被安全策略拒绝：")
    ):
        return
    terms = get_redact_terms()
    command_label = redact(command, terms)[:200]
    lines = [line.strip() for line in content[:exit_marker.start()].splitlines() if line.strip()]
    relevant = [
        line for line in lines
        if any(token in line for token in ("Tests run:", "BUILD ", "[ERROR]", "FAILED", " passed"))
    ]
    excerpt = redact(" | ".join((relevant or lines)[-3:]), terms)[-300:]
    state.last_validation = (
        f"{command_label}（退出码 {exit_marker[1]}）" + (f"。{excerpt}" if excerpt else "")
    )


def _context(request: ToolCallRequest | ModelRequest) -> TurnContext | None:
    context = getattr(getattr(request, "runtime", None), "context", None)
    return context if isinstance(context, TurnContext) else current_turn()


class ToolBudgetMiddleware(AgentMiddleware, MiddlewareProvider):
    """Count each attempted tool call once in the shared turn state."""

    @classmethod
    def build(cls, context: MiddlewareContext) -> ToolBudgetMiddleware:
        return cls(
            agent=context.role,
            limit=context.settings.turn_tool_call_limit,
            warning=context.settings.turn_tool_call_warning,
        )

    def __init__(
        self, *, agent: str = MAIN_AGENT, limit: int = DEFAULT_TURN_TOOL_CALL_LIMIT,
        warning: int = DEFAULT_TURN_TOOL_CALL_WARNING,
    ) -> None:
        self._agent = agent
        self._limit = limit
        self._warning = min(warning, max(1, limit - 1)) if limit and warning else 0

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        context = _context(request)
        if context is None:
            return await handler(request)
        state = context.guard
        call_id = request.tool_call.get("id")
        if not state.note_attempt(self._agent, call_id):
            return await handler(request)
        if state.tool_attempts == self._warning:
            logger.warning(
                "本轮工具请求预警：已尝试 %d / %d 次",
                state.tool_attempts, self._limit, extra={"agent": self._agent},
            )
        if self._limit and state.tool_attempts > self._limit:
            name = str(request.tool_call.get("name") or "unknown")
            logger.warning(
                "工具总量守卫中止本轮：第 %d 次请求 `%s` 未执行（上限 %d）",
                state.tool_attempts, name, self._limit, extra={"agent": self._agent},
            )
            if audit := current_recorder():
                audit.record(
                    actor=self._agent, kind="decision", name=name, status="blocked",
                    call_id=call_id, detail={
                        "guard": "tool_budget", "count": state.tool_attempts,
                        "threshold": self._limit,
                    },
                )
            raise state.abort_tool_budget(name, self._limit)
        return await handler(request)

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        context = _context(request)
        if context is None:
            return await handler(request)
        state = context.guard
        if state.should_notify(self._agent, self._warning):
            remaining = max(0, self._limit - state.tool_attempts)
            warning = (
                f"本轮工具预算预警：主控与子智能体合计已请求 {state.tool_attempts} 次，"
                f"还可请求 {remaining} 次。优先完成当前验证，汇报已完成项和剩余工作。"
            )
            base = request.system_message
            text = "\n\n".join(part for part in (base.text if base else "", warning) if part)
            request = request.override(system_message=SystemMessage(content=text))
        return await handler(request)


class LoopGuardMiddleware(AgentMiddleware, MiddlewareProvider):
    """按角色和有效输入统计本轮重复请求。"""

    @classmethod
    def build(cls, context: MiddlewareContext) -> LoopGuardMiddleware:
        return cls(agent=context.role, settings=context.settings, repeats=context.settings.loop_guard_repeats)

    def __init__(self, *, agent: str = MAIN_AGENT, repeats: int = 5, settings: Settings | None = None) -> None:
        self._repeats = repeats
        self._settings = settings
        #: 这一份守卫替谁数（主控还是某个子智能体角色）：既是计数的分账键，也是日志署名。
        #: 子智能体那三份在 ``subagents.py`` 里按角色各建一个实例。
        self._agent = agent

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        context = _context(request)
        if context is None:
            return await handler(request)
        state = context.guard

        call = request.tool_call
        name = str(call.get("name") or "")
        args = call.get("args")
        command = args.get("command") if name == "execute" and isinstance(args, Mapping) else None
        directory = ""
        backend = None
        if isinstance(command, str):
            from ai_coding_harness.session.workspace import default_repo_dir

            backend = context.runtime.backend
            if context.task:
                directory = context.task.repo_dir
            elif self._settings:
                directory = default_repo_dir(self._settings, context.session)
        validation = isinstance(command, str) and is_validation_command(command, directory)
        version = ""
        if self._repeats > 0 and validation and backend and directory:
            try:
                current = await validation_input_version(backend, directory)
            except Exception as exc:  # noqa: BLE001 - failed probes keep the last verified input
                logger.debug("验证输入探测失败：%s", type(exc).__name__)
                current = ""
            if current:
                state.validation_version = current
            version = state.validation_version
        if state.aborted is not None:
            raise state.aborted
        call_id = call.get("id")
        count = state.note_call(
            name, args, self._agent, call_id=call_id, input_version=version,
        ) if self._repeats > 0 else 0
        if self._repeats <= 0 or count < self._repeats:
            result = await handler(request)
            if validation and isinstance(command, str) and isinstance(result, ToolMessage):
                _record_validation(state, command, result)
            return result
        command_label = (
            "；命令 " + redact(command, get_redact_terms())[:200]
            if isinstance(command, str)
            else ""
        )
        if audit := current_recorder():
            detail, _ = tool_failure_evidence(name, args, audit.terms)
            audit.record(
                actor=self._agent, kind="decision", name=name, status="blocked",
                call_id=call_id, detail={
                    **detail, "guard": "repeat_call", "count": count,
                    "threshold": self._repeats, "interrupted": count > self._repeats,
                },
            )
        if count == self._repeats:
            logger.warning(
                "循环守卫拦下 `%s`：第 %d 次相同输入请求，前 %d 次已放行，本次未执行%s",
                name or "该工具",
                count,
                count - 1,
                command_label,
                extra={"agent": self._agent},
            )
            return ToolMessage(
                content=_warning(name or "该工具", count),
                name=name or "unknown",
                tool_call_id=call.get("id") or "",
                status="error",
            )
        logger.warning(
            "循环守卫中止本轮：`%s` 第 %d 次相同输入请求（阈值 %d），本次未执行%s",
            name or "该工具",
            count,
            self._repeats,
            command_label,
            extra={"agent": self._agent},
        )
        raise state.abort(name, count)
