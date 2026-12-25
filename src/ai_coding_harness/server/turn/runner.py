"""Orchestrate a prepared turn for chat and approval resume."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.profiles import PLAN_FORM, QA_FORM, profile_for
from ai_coding_harness.agent.turn_context import TurnContext
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database
from ai_coding_harness.observability.execution_audit import AUDIT_RUN_METADATA_KEY
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.session.manager import SessionManager

from .approvals import ApprovalStore
from .changes import TurnChanges
from .clarify import TurnClarifications
from .collector import TurnStreamCollector
from .continuation import TurnContinuation
from .execution import TurnExecution
from .execution_scope import TurnExecutionScope
from .finalizer import TurnFinalizer
from .graph_runner import TurnGraphRunner, TurnGraphState
from .output_checkpoint import TurnOutputCheckpoint
from .records import TurnRecords
from .usage import TurnUsage

logger = logging.getLogger(__name__)


class TurnExecutor:
    """Coordinate the execution scope, graph, output snapshots, and final result."""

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
        self._records = records
        self._usage = usage
        self._execution_scope = TurnExecutionScope(database)
        self._graph_runner = TurnGraphRunner(
            manager=manager, approvals=approvals, records=records, usage=usage, database=database,
        )
        self._finalizer = TurnFinalizer(
            manager=manager, changes=changes, clarifications=clarifications, records=records, usage=usage,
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
        async with self._execution_scope.open(execution):
            if started_at is None:
                started_at = time.perf_counter()
            message = context.request.message
            graph = self._prepare_graph(
                execution, agent=agent, graph_input=graph_input, clarification=clarification,
                continuation=continuation,
            )
            checkpoint = TurnOutputCheckpoint(
                context=context, collector=graph.collector, records=self._records, usage=self._usage,
                intent=intent, terms=terms, model_role=graph.profile.form,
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
                graph.collector.close_draft()
                await self._finalizer.record_interrupted(execution, graph, started_at=started_at)
                raise
            except TurnStop as stop:
                graph.collector.close_draft()
                # An inner guard can also mark the state without propagating its exception.
                context.guard.aborted = stop
            except Exception as exc:
                graph.collector.close_draft()
                await self._finalizer.record_interrupted(execution, graph, started_at=started_at, exc=exc)
                raise
            finally:
                await checkpoint.stop()
            async with aclosing(self._finalizer.finish(
                execution, graph, started_at=started_at, original_message=message,
                clarification_requested=clarification is not None,
            )) as frames:
                async for frame in frames:
                    yield frame

    def _prepare_graph(
        self,
        execution: TurnExecution,
        *,
        agent: CompiledStateGraph,
        graph_input: dict[str, Any] | Command,
        clarification: dict[str, Any] | None,
        continuation: TurnContinuation | None,
    ) -> TurnGraphState:
        context, intent, terms = execution.context, execution.intent, execution.terms
        session = context.session
        profile = profile_for(intent)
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
            len(context.request.message),
            extra={"agent": MAIN_AGENT},
        )
        # 恢复时沿用审批快照里的参照；本轮新绑定或创建的目标由工具登记。
        collector = TurnStreamCollector(
            terms=terms,
            allow_todos=profile.form != QA_FORM,
            show_progress=clarification is None,
            run_id=current_logical_run.get() or "",
            saved=continuation.stream if continuation is not None else None,
        )
        # Handoff's isolated stream contributes usage to the same turn.
        context.handoff.usage_sink = collector.run_log.merge_usage
        return TurnGraphState(agent, graph_input, config, profile, collector)
