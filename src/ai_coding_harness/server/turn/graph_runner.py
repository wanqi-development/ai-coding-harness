"""Drive LangGraph events and handle graph interrupts for a prepared turn."""

import logging
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, Interrupt

from ai_coding_harness.agent.profiles import AgentProfile
from ai_coding_harness.db import Database
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.tools.review import SAVE_REVIEW_TOOL

from .approvals import ApprovalStore
from .binding_service import WorkspaceBindingService
from .collector import StreamSignal, ToolFinished, TurnStreamCollector, redact_run_payload
from .continuation import TurnContinuation
from .execution import TurnExecution
from .records import TurnRecords
from .task_target import bind_work_target
from .usage import TurnUsage

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class TurnGraphState:
    agent: CompiledStateGraph
    graph_input: dict[str, Any] | Command
    config: RunnableConfig
    profile: AgentProfile
    collector: TurnStreamCollector


class TurnGraphRunner:
    def __init__(
        self,
        *,
        manager: SessionManager,
        approvals: ApprovalStore,
        records: TurnRecords,
        usage: TurnUsage,
        database: Database | None,
    ) -> None:
        self._manager = manager
        self._approvals = approvals
        self._usage = usage
        self._database = database
        self._binding = WorkspaceBindingService(
            manager=manager, database=database, records=records, bind_fn=bind_work_target,
        )

    async def run(
        self,
        execution: TurnExecution,
        graph: TurnGraphState,
        *,
        clarification: dict[str, Any] | None,
    ) -> AsyncIterator[dict[str, Any]]:
        context = execution.context
        context.binding_service = self._binding
        approval_turn = {
            "message": context.request.message,
            "intent": execution.intent,
            "clarification": clarification,
        }
        # v3 的 astream_events 返回的是协程，得先 await 出流（v2 直接就是流）
        stream = await graph.agent.astream_events(
            graph.graph_input, config=graph.config, context=context, version="v3",
        )
        async with aclosing(self._collect_events(execution, graph, stream)) as frames:
            async for frame in frames:
                yield frame
        interrupts = await stream.interrupts() if callable(getattr(stream, "interrupts", None)) else ()

        get_output = getattr(stream, "output", None)
        if callable(get_output):
            graph.collector.finish(await get_output())
        else:
            graph.collector.finish(None, events_only=True)
        for item in interrupts:
            approval = await self._bind_approval(execution, graph, item, approval_turn)
            frame = {"type": "approval", "approval": redact_run_payload(approval, execution.terms)}
            execution.mark_paused()
            yield frame

    async def _collect_events(
        self,
        execution: TurnExecution,
        graph: TurnGraphState,
        stream: AsyncIterable[dict[str, Any]],
    ) -> AsyncIterator[dict[str, Any]]:
        context = execution.context
        async for event in stream:
            for item in graph.collector.feed(event):
                session = context.session
                if item is StreamSignal.USAGE_CHANGED:
                    live = self._usage.live(
                        session, execution.intent, graph.collector.run_log,
                        accounting=context.accounting, model_role=graph.profile.form,
                    )
                    if live is not None:
                        yield {"type": "usage", "usage": live}
                elif isinstance(item, ToolFinished):
                    if item.name == SAVE_REVIEW_TOOL and context.pr.review_payload:
                        yield {"type": "review", "review": context.pr.review_payload}
                    for pending in context.events.drain():
                        yield pending
                else:
                    yield item
        for pending in context.events.drain():
            yield pending

    async def _bind_approval(
        self,
        execution: TurnExecution,
        graph: TurnGraphState,
        item: Interrupt,
        approval_turn: dict[str, Any],
    ) -> dict[str, Any]:
        payload = item.value
        if not isinstance(payload, dict) or payload.get("kind") not in {
            "git_approval",
            "plan_delete",
            "skill_publish",
            "command_environment",
        }:
            raise RuntimeError("Unsupported graph interrupt")
        context = execution.context
        approval_id = payload.get("approval_id")
        if not isinstance(approval_id, str) or not approval_id:
            raise RuntimeError("Missing approval ID")
        continuation = TurnContinuation.capture(context, graph.collector, execution.terms, approval_id=approval_id)
        task = context.approval_tasks.get(approval_id)
        if task and task.operation == "repair":
            from .local_repair import capture_repair_progress

            scope = nullcontext() if task is context.task else context.use_resource((task.task_id, task.session_repo_id))
            with scope:
                if context.task != task:
                    raise ValueError("暂停前修复工作区已变化，无法保存原审批进度。")
                await capture_repair_progress(context, continuation.state["task_context"])
        return await self._approvals.bind_interrupt(
            execution.context.session,
            approval_id,
            item.id,
            **approval_turn,
            **continuation.to_details(),
        )
