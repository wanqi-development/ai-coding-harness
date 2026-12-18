"""Execute a prepared turn, shared by new requests and approval resume."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from ai_coding_harness.agent.clarification import (
    clarification_fallback_text,
    parse_clarification,
)
from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.logging import log_turn_calls
from ai_coding_harness.agent.profiles import (
    PLAN_FORM,
    QA_FORM,
    profile_for,
)
from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database
from ai_coding_harness.observability.execution_audit import AUDIT_RUN_METADATA_KEY
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.session.manager import SessionManager

from .approvals import ApprovalStore
from .changes import TurnChanges
from .clarify import TurnClarifications
from .collector import TurnStreamCollector
from .continuation import TurnContinuation
from .execution import TurnExecution
from .execution_scope import TurnExecutionScope
from .graph_runner import TurnGraphRunner, TurnGraphState
from .output_checkpoint import TurnOutputCheckpoint
from .records import TurnRecords
from .usage import TurnUsage

logger = logging.getLogger(__name__)


def _elapsed_ms(started_at: float) -> int:
    return max(0, round((time.perf_counter() - started_at) * 1000))


class TurnExecutor:
    """Run the graph, handle business signals, and persist the turn result."""

    def __init__(
        self,
        *,
        settings: Settings,
        manager: SessionManager,
        approvals: ApprovalStore,
        changes: TurnChanges,
        clarifications: TurnClarifications,
        records: TurnRecords,
        usage: TurnUsage,
        database: Database | None = None,
    ) -> None:
        self._settings = settings
        self._manager = manager
        self._changes = changes
        self._clarifications = clarifications
        self._records = records
        self._usage = usage
        self._execution_scope = TurnExecutionScope(database)
        self._graph_runner = TurnGraphRunner(
            manager=manager, approvals=approvals, records=records, usage=usage, database=database,
        )

    async def execute(
        self,
        context: TurnContext,
        intent: str,
        terms: tuple[str, ...],
        *,
        agent: CompiledStateGraph,
        graph_input: dict[str, Any] | Command,
        clarification: dict[str, Any] | None = None,
        started_at: float | None = None,
        continuation: TurnContinuation | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        execution = TurnExecution(context, intent, terms)
        async with (
            self._execution_scope.open(execution),
            aclosing(self._execute(
                execution,
                clarification=clarification, started_at=started_at,
                agent=agent, graph_input=graph_input, continuation=continuation,
            )) as stream,
        ):
            async for frame in stream:
                yield frame

    async def _execute(
        self,
        execution: TurnExecution,
        *,
        agent: CompiledStateGraph,
        graph_input: dict[str, Any] | Command,
        clarification: dict[str, Any] | None = None,
        started_at: float | None = None,
        continuation: TurnContinuation | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        context, intent, terms = execution.context, execution.intent, execution.terms
        session, message = context.session, context.request.message
        profile = profile_for(intent)
        if started_at is None:
            started_at = time.perf_counter()
        audit = context.execution_audit
        config = RunnableConfig(
            metadata={AUDIT_RUN_METADATA_KEY: audit.execution_id} if audit is not None else {},
            configurable={
                "thread_id": self._manager.thread_id(session),
                "session_id": session.public_id,
                "project_id": getattr(getattr(session, "repo", None), "full_name", None),
                # QA 根据会话上下文决定回答、交接或提问
                "clarification": clarification,
                # 智能体是长期存活对象，词表只能逐轮经 config 注入（脱敏中间件读它）
                "redact_terms": terms,
                # 仅由外层汇总整轮调用次数。
                "log_outer_turn_calls": True,
                # WorkerRunHub grants one turn at a time. A planning turn has no active coder.
                "allow_stopped_plan_close": profile.form == PLAN_FORM,
            },
            recursion_limit=self._settings.agent_recursion_limit,
        )
        logger.info(
            "派发智能体：public_id=%s intent=%s 消息 %d 字",
            session.public_id,
            intent,
            len(message),
            extra={"agent": MAIN_AGENT},
        )
        collector = TurnStreamCollector(
            terms=terms,
            allow_todos=profile.form != QA_FORM,
            show_progress=clarification is None,
            saved=continuation.stream if continuation is not None else None,
        )
        run_log = collector.run_log
        # Handoff's isolated stream contributes usage to the same turn.
        context.handoff.usage_sink = run_log.merge_usage
        # 恢复时沿用审批快照里的参照；本轮新绑定或创建的目标由工具登记。

        async def record_interrupted(
            *,
            exc: Exception | None = None,
            stop: TurnStop | None = None,
            include_changes: bool = False,
        ) -> dict[str, Any] | None:
            session = context.session
            log_turn_calls(context.accounting, interrupted=True)
            result = collector.snapshot()
            progress = result.progress
            if stop is not None and result.text:
                progress.append(result.text)
            usage = self._usage.snapshot(
                session,
                intent,
                run_log,
                accounting=context.accounting,
                interrupted=True,
                model_role=profile.form,
            )
            refs = context.pr.refs
            changes = (
                await self._changes.for_round(session, refs) if include_changes and refs else None
            )
            self._usage.log_cost(
                session,
                intent,
                usage,
                chars=len(result.text),
            )
            await self._records.record_interrupted(
                session,
                "",
                result.parts,
                intent,
                terms,
                exc,
                progress=progress,
                closing=stop.marker if stop is not None else None,
                extra=stop.extra if stop is not None else None,
                usage=usage,
                changes=changes,
                elapsed_ms=_elapsed_ms(started_at),
            )
            return changes

        graph = TurnGraphState(agent, graph_input, config, profile, collector)
        checkpoint = TurnOutputCheckpoint(
            context=context, collector=collector, records=self._records, usage=self._usage,
            intent=intent, terms=terms, model_role=profile.form,
            interval=self._settings.run_output_checkpoint_interval_seconds,
        )
        checkpoint.start()

        try:
            async with aclosing(self._graph_runner.run(execution, graph, clarification=clarification)) as stream:
                async for frame in stream:
                    yield frame
            if execution.paused:
                await checkpoint.save_paused()
                yield {"type": "done", "paused": True}
                return
        except asyncio.CancelledError:
            collector.close_draft()
            await record_interrupted()
            raise
        except TurnStop as stop:
            collector.close_draft()
            # An inner guard can also mark the state without propagating its exception.
            context.guard.aborted = stop
        except Exception as exc:
            collector.close_draft()
            await record_interrupted(exc=exc, include_changes=True)
            raise
        finally:
            await checkpoint.stop()

        session = context.session
        result = collector.snapshot()
        if context.guard.aborted is not None:
            stop = context.guard.aborted
            changes = await record_interrupted(stop=stop, include_changes=True)
            if changes is not None:
                yield {"type": "changes", "changes": changes}
            yield {"type": "ai", "content": stop.marker}
            return

        text = result.text
        clarification_frame: dict[str, Any] | None = None
        if clarification is not None:
            parsed = parse_clarification(text)
            if parsed is not None:
                clarification_frame = await self._clarifications.save(
                    session,
                    original_message=message,
                    question=parsed.question,
                    options=[option.as_dict() for option in parsed.options],
                    steps=[step.as_dict() for step in parsed.steps],
                )
                if clarification_frame is not None:
                    text = parsed.question
            # 模型没按协议输出 / 落库失败：退回可读文本，绝不把协议 JSON 发给用户。
            if clarification_frame is None and text:
                text = clarification_fallback_text(text, parsed)

        logger.info(
            "智能体完成：public_id=%s intent=%s 工具请求 %d 次 / 输出 %d 字",
            session.public_id,
            intent,
            context.guard.tool_attempts,
            len(text),
            extra={"agent": MAIN_AGENT},
        )
        usage = self._usage.snapshot(
            session, intent, run_log, accounting=context.accounting, model_role=profile.form
        )
        self._usage.log_cost(
            session,
            intent,
            usage,
            chars=len(text),
        )
        extra: dict[str, Any] = {
            "intent": intent,
            "usage": usage,
            "elapsed_ms": _elapsed_ms(started_at),
        }
        if clarification_frame is not None:
            extra["clarification"] = clarification_frame
        if clarification_frame is None and (parts := result.record_parts(text, terms)):
            extra["parts"] = parts
        # 「这一轮改了什么」：只有本轮**建过 PR** 才算数（用户口径：这就是「写完 + 提了 PR」的场景）。
        # 算不出来（本地没缓存过这个仓库 / 缺分支）就整块不出现 —— 宁可不显示，也不显示半份。
        refs = context.pr.refs
        changes = await self._changes.for_round(session, refs) if refs else None
        if changes is not None:
            extra["changes"] = changes
        if getattr(self._manager, "_checkpointer", None) is not None and hasattr(graph.agent, "aget_state"):
            try:
                snapshot = await graph.agent.aget_state(graph.config)
                checkpoint_id = (snapshot.config.get("configurable") or {}).get("checkpoint_id")
                if not snapshot.next and isinstance(checkpoint_id, str):
                    extra["completed_checkpoint_id"] = checkpoint_id
            except Exception:
                logger.warning("无法记录分支用 checkpoint，保留对话历史", exc_info=True)
        record_id = await self._records.record(
            session,
            type="assistant",
            summary=text[:200],
            content=text,
            extra=extra,
        )
        if text and clarification_frame is None:
            yield {"type": "ai", "content": text}
        if clarification_frame is not None:
            yield {"type": "clarification", "clarification": clarification_frame}
        if changes is not None:
            yield {"type": "changes", "changes": changes}
        # 最后把这一轮的账推给前端：**落在正文之后**，这样它贴在回复末尾（前端按顺序处理帧），
        # 也不必让用户刷新页面才看到本轮的消耗与上下文压力。落库那份与这一帧同源。
        yield {
            "type": "usage", "usage": extra["usage"],
            **({"record_id": record_id} if type(record_id) is int else {}),
        }
