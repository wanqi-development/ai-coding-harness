"""Drive LangGraph events and handle graph interrupts for a prepared turn."""

import logging
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, Interrupt

from ai_coding_harness.agent.profiles import AgentProfile
from ai_coding_harness.agent.target_scope import BindingError, select_target
from ai_coding_harness.db import Database
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.tools.review import SAVE_REVIEW_TOOL
from ai_coding_harness.tools.work_task import WORK_TARGET_INTERRUPT

from .approvals import ApprovalStore
from .collector import StreamSignal, ToolFinished, TurnStreamCollector, redact_run_payload
from .common import _PLAN_TOOLS
from .continuation import TurnContinuation
from .execution import TurnExecution
from .records import TurnRecords
from .task_target import WorkTarget, bind_work_target
from .usage import TurnUsage

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class TurnGraphState:
    agent: CompiledStateGraph
    graph_input: dict[str, Any] | Command
    config: RunnableConfig
    profile: AgentProfile
    collector: TurnStreamCollector
    last_plan: dict[str, Any] | None = None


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
        self._records = records
        self._usage = usage
        self._database = database

    async def run(
        self,
        execution: TurnExecution,
        graph: TurnGraphState,
        *,
        clarification: dict[str, Any] | None,
    ) -> AsyncIterator[dict[str, Any]]:
        context = execution.context
        approval_turn = {
            "message": context.request.message,
            "intent": execution.intent,
            "clarification": clarification,
        }
        while True:
            # v3 的 astream_events 返回的是协程，得先 await 出流（v2 直接就是流）
            stream = await graph.agent.astream_events(
                graph.graph_input, config=graph.config, context=context, version="v3",
            )
            async with aclosing(self._collect_events(execution, graph, stream)) as frames:
                async for frame in frames:
                    yield frame
            interrupts = await stream.interrupts() if callable(getattr(stream, "interrupts", None)) else ()
            internal = [
                item for item in interrupts
                if isinstance(item.value, dict) and item.value.get("kind") == WORK_TARGET_INTERRUPT
            ]
            if not internal:
                break
            if len(interrupts) != 1:
                raise RuntimeError("A workspace binding must be the only interrupt in its tool batch")
            await self._resume_after_workspace_binding(execution, graph, internal[0])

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
        session = context.session
        async for event in stream:
            for item in graph.collector.feed(event):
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
                    # A resumed plan may predate another visible plan in the same session.
                    task = context.task
                    bound_id = task.plan_id if task else None
                    plan_bound = task is not None and bound_id is not None and (
                        item.name == "create_pr" or (item.name == "openWorkTask" and not task.plan_read_only)
                    )
                    if item.name in _PLAN_TOOLS or plan_bound:
                        if item.name == "deletePlan":
                            plan_id = None
                        elif plan_bound or item.name in {"recordPlanStep", "update_step_definition"}:
                            plan_id = bound_id or context.plan.confirmed_plan_id
                        else:
                            plan_id = context.plan.plan_id
                        latest = await self._records.plan_snapshot(session, plan_id=plan_id)
                        if latest != graph.last_plan:
                            graph.last_plan = latest
                            if latest is not None:
                                await self._records.record_plan_once(session, latest)
                            yield {"type": "plan", "plan": latest}
                    for pending in context.events.drain():
                        yield pending
                else:
                    yield item
        for pending in context.events.drain():
            yield pending

    async def _resume_after_workspace_binding(
        self, execution: TurnExecution, graph: TurnGraphState, item: Interrupt,
    ) -> None:
        context = execution.context
        try:
            target = WorkTarget.model_validate(item.value)
            if context.plan.awaiting_confirmation_id is not None and target.operation in {"execute", "resume"}:
                raise BindingError(
                    "PLAN_AWAITING_CONFIRMATION",
                    f"方案 #{context.plan.awaiting_confirmation_id} 等待用户确认，本轮不能开始实施。",
                )
            await select_target(
                self._database, context.session, context.target_scope,
                task_id=target.task_id, plan_id=target.plan_id, pr_number=target.pr_number,
                session_repo_id=target.session_repo_id, operation=target.operation, review_id=target.review_id,
            )
            if target.task_id is None and context.target_scope.task_id is not None:
                target = target.model_copy(update={
                    "task_id": context.target_scope.task_id, "plan_id": None, "pr_number": None,
                    "relation": "same",
                })
            if target.operation == "repair" and target.review_id is None and context.target_scope.review_id is not None:
                target = target.model_copy(update={"review_id": context.target_scope.review_id})
            session, runtime = await bind_work_target(
                self._manager, self._database, self._records, context.session, context.runtime, target,
                scope=context.target_scope,
            )
        except ValueError as exc:
            result = context.target_scope.error(
                exc.code if isinstance(exc, BindingError) else "BINDING_FAILED",
                "绑定工作区失败：" + redact(str(exc), execution.terms),
            )
        except Exception:
            logger.exception("绑定任务工作区失败")
            result = context.target_scope.error("BINDING_FAILED", "无法安全准备目标工作区。")
        else:
            context.target_scope.failure = None
            context.bind_workspace(session, runtime)
            if runtime.task.pull_request_id is not None:
                context.pr.refs = {"head": runtime.task.branch, "base": runtime.task.base_ref}
            if runtime.task.plan_id is not None:
                context.plan.bind(runtime.task.plan_id, delivery_only=runtime.task.plan_read_only)
            graph.config["configurable"]["project_id"] = session.repo.full_name
            graph.agent = self._manager.get_agent(runtime, session, graph.profile)
            result = {
                **(runtime.task_payload() or {}),
                "worktree": runtime.task.repo_dir,
                "session_repo_id": runtime.task.session_repo_id,
            }
        context.binding_failed = isinstance(result, str)
        graph.graph_input = Command(resume={item.id: result})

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
        continuation = TurnContinuation.capture(execution.context, graph.collector, execution.terms)
        if execution.context.task and execution.context.task.operation == "repair":
            from .local_repair import capture_repair_progress

            await capture_repair_progress(execution.context, continuation.state["task_context"])
        return await self._approvals.bind_interrupt(
            execution.context.session,
            payload["approval_id"],
            item.id,
            **approval_turn,
            **continuation.to_details(),
        )
