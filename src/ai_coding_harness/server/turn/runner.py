"""Execute a prepared turn, shared by new requests and approval resume."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import UTC, datetime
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
from ai_coding_harness.db.dao.execution_runs import ExecutionStatus, transition
from ai_coding_harness.db.models import ExecutionRun
from ai_coding_harness.observability.execution_audit import (
    AUDIT_RUN_METADATA_KEY,
    ExecutionRecorder,
    sanitize,
)
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.server.output_run_context import (
    current_execution_id,
    current_execution_outcome,
    current_logical_run,
)
from ai_coding_harness.session.manager import SessionManager
from ai_coding_harness.tools.review import SAVE_REVIEW_TOOL, cleanup_pr_review_snapshots
from ai_coding_harness.tools.work_task import WORK_TARGET_INTERRUPT

logger = logging.getLogger(__name__)

from .approvals import ApprovalStore
from .changes import TurnChanges
from .clarify import TurnClarifications
from .collector import StreamSignal, ToolFinished, TurnStreamCollector, redact_run_payload
from .common import (
    _PLAN_TOOLS,
)
from .continuation import TurnContinuation
from .records import TurnRecords
from .task_target import WorkTarget, bind_work_target
from .usage import TurnUsage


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
        self._approvals = approvals
        self._changes = changes
        self._clarifications = clarifications
        self._records = records
        self._usage = usage
        self._database = database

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
        session = context.session
        audit = None
        execution_id = current_execution_id.get()
        outcome = current_execution_outcome.get()
        if self._database is not None and execution_id is not None:
            logical_run_id = current_logical_run.get() or execution_id
            now = datetime.now(UTC)
            project = getattr(getattr(session, "repo", None), "full_name", "")
            task_id = context.task.task_id if context.task else None
            try:
                async with self._database.session() as db:
                    if outcome is not None:
                        started = await transition(
                            db, execution_id=execution_id, session_id=session.db_id,
                            expected=(ExecutionStatus.RUNNING,), status=ExecutionStatus.RUNNING,
                            project=project, intent=intent, task_id=task_id,
                        )
                    else:
                        started = await transition(
                            db, execution_id=execution_id, session_id=session.db_id,
                            expected=(ExecutionStatus.QUEUING, ExecutionStatus.QUEUED),
                            status=ExecutionStatus.RUNNING, started_at=now,
                            project=project, intent=intent, task_id=task_id,
                            job_payload=None, next_attempt_at=None,
                        )
                    if outcome is None and not started and await db.get(ExecutionRun, execution_id) is None:
                        # Local runs and jobs already in Redis before the migration.
                        db.add(ExecutionRun(
                            id=execution_id, run_id=logical_run_id,
                            execution_type="resume" if continuation is not None else "chat",
                            session_id=session.db_id, thread_id=str(session.public_id),
                            project=project, intent=intent, task_id=task_id,
                            status=ExecutionStatus.RUNNING, created_at=now, started_at=now,
                        ))
                        started = True
            except Exception:
                logger.warning("Could not create execution record %s", execution_id, exc_info=True)
            else:
                if started:
                    audit = ExecutionRecorder(
                        self._database, execution_id=execution_id, logical_run_id=logical_run_id, terms=terms,
                    )
        context.execution_audit = audit
        paused = False
        status = ExecutionStatus.COMPLETED
        detail: dict[str, Any] = {}
        try:
            async with aclosing(self._execute(
                context, intent, terms,
                clarification=clarification, started_at=started_at,
                agent=agent, graph_input=graph_input, continuation=continuation,
            )) as stream:
                async for frame in stream:
                    if frame["type"] == "approval" or (frame["type"] == "done" and frame.get("paused")):
                        paused = True
                        status = ExecutionStatus.PAUSED
                    yield frame
        except (asyncio.CancelledError, GeneratorExit):
            status = ExecutionStatus.CANCELLED
            raise
        except Exception as exc:
            status = ExecutionStatus.FAILED
            detail = {"error_type": type(exc).__name__, "message": redact(str(exc), terms)[:800]}
            raise
        finally:
            if not paused and context.pr.review_snapshot_dirs:
                try:
                    await cleanup_pr_review_snapshots(context.runtime.backend, context.pr)
                except Exception:
                    logger.exception("回收 PR 审查快照失败")
            context.execution_audit = None
            if context.guard.aborted is not None:
                status = ExecutionStatus.INTERRUPTED
                detail = {"message": context.guard.aborted.marker, **context.guard.aborted.extra}
            if outcome is not None and status != ExecutionStatus.COMPLETED:
                outcome.status = status
                outcome.detail = sanitize(detail, terms)
            if audit is not None:
                task = context.task
                try:
                    async with self._database.session() as db:
                        await transition(
                            db, execution_id=audit.execution_id, session_id=session.db_id,
                            expected=(ExecutionStatus.RUNNING,),
                            status=status if outcome is None else ExecutionStatus.RUNNING,
                            **({"finished_at": datetime.now(UTC), "stop_detail": sanitize(detail, terms)}
                               if outcome is None else {}),
                            **({"task_id": task.task_id} if task else {}),
                        )
                except Exception:
                    logger.warning("Could not finalize execution %s", audit.execution_id, exc_info=True)
                finally:
                    await audit.finish()

    async def _execute(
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
        session, message = context.session, context.request.message
        profile = profile_for(intent)
        if started_at is None:
            started_at = time.perf_counter()
        approval_turn = {"message": message, "intent": intent, "clarification": clarification}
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
        last_plan: dict[str, Any] | None = None
        # 恢复时沿用审批快照里的参照；本轮新绑定或创建的目标由工具登记。

        async def record_interrupted(
            *,
            exc: Exception | None = None,
            stop: TurnStop | None = None,
            include_changes: bool = False,
        ) -> dict[str, Any] | None:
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

        logical_run_id = current_logical_run.get() or current_execution_id.get()
        last_checkpoint: str | None = None

        async def save_partial(*, status: str = "partial") -> None:
            nonlocal last_checkpoint
            if logical_run_id is None:
                return
            result = collector.snapshot(include_draft=True)
            usage = self._usage.snapshot(
                session, intent, run_log, accounting=context.accounting,
                commit_context=False, model_role=profile.form,
            )
            extra = {
                "intent": intent, "usage": usage,
                "parts": result.record_parts(result.text, terms),
            }
            fingerprint = json.dumps([result.text, extra], ensure_ascii=False, sort_keys=True)
            if status == "paused" or fingerprint != last_checkpoint:
                saved = await self._records.save_output_snapshot(
                    session, logical_run_id, result.text, extra, status=status,
                )
                if saved is not None:
                    last_checkpoint = fingerprint

        async def checkpoint_loop() -> None:
            while True:
                await asyncio.sleep(self._settings.run_output_checkpoint_interval_seconds)
                try:
                    await save_partial()
                except Exception:
                    logger.exception("输出快照任务失败：run_id=%s", logical_run_id)

        checkpoint = asyncio.create_task(checkpoint_loop()) if logical_run_id else None

        # v3 的 astream_events 返回的是协程，得先 await 出流（v2 直接就是流）
        try:
            while True:
                stream = await agent.astream_events(
                    graph_input,
                    config=config,
                    context=context,
                    version="v3",
                )
                async for event in stream:
                    for item in collector.feed(event):
                        if item is StreamSignal.USAGE_CHANGED:
                            live = self._usage.live(
                                session,
                                intent,
                                run_log,
                                accounting=context.accounting,
                                model_role=profile.form,
                            )
                            if live is not None:
                                yield {"type": "usage", "usage": live}
                        elif isinstance(item, ToolFinished):
                            if item.name == SAVE_REVIEW_TOOL and context.pr.review_payload:
                                yield {"type": "review", "review": context.pr.review_payload}
                            if item.name in _PLAN_TOOLS:
                                latest = await self._records.plan_snapshot(session)
                                if latest != last_plan:
                                    last_plan = latest
                                    if latest is not None:
                                        await self._records.record_plan_once(session, latest)
                                    yield {"type": "plan", "plan": latest}
                            for event in context.events.drain():
                                yield event
                        else:
                            yield item
                for event in context.events.drain():
                    yield event
                interrupts = await stream.interrupts() if callable(getattr(stream, "interrupts", None)) else ()
                internal = [item for item in interrupts if isinstance(item.value, dict)
                            and item.value.get("kind") == WORK_TARGET_INTERRUPT]
                if not internal:
                    break
                if len(interrupts) != 1:
                    raise RuntimeError("A workspace binding must be the only interrupt in its tool batch")
                item = internal[0]
                try:
                    target = WorkTarget.model_validate(item.value)
                    session, runtime = await bind_work_target(
                        self._manager, self._database, self._records, session, context.runtime, target,
                    )
                except ValueError as exc:
                    result = "绑定工作区失败：" + redact(str(exc), terms)
                except Exception:
                    logger.exception("绑定任务工作区失败")
                    result = "无法安全准备目标工作区。"
                else:
                    context.bind_workspace(session, runtime)
                    if runtime.task.pull_request_id is not None:
                        context.pr.refs = {"head": runtime.task.branch, "base": runtime.task.base_ref}
                    if runtime.task.plan_id is not None:
                        context.plan.bind(runtime.task.plan_id, delivery_only=runtime.task.delivery_only)
                    config["configurable"]["project_id"] = session.repo.full_name
                    agent = self._manager.get_agent(runtime, session, profile)
                    result = {**(runtime.task_payload() or {}), "worktree": runtime.task.repo_dir,
                              "session_repo_id": runtime.task.session_repo_id}
                context.binding_failed = isinstance(result, str)
                graph_input = Command(resume={item.id: result})
            get_output = getattr(stream, "output", None)
            if callable(get_output):
                collector.finish(await get_output())
            else:
                collector.finish(None, events_only=True)
            if interrupts:
                for item in interrupts:
                    payload = item.value
                    if not isinstance(payload, dict) or payload.get("kind") not in {
                        "git_approval",
                        "plan_delete",
                        "skill_publish",
                        "command_environment",
                    }:
                        raise RuntimeError("Unsupported graph interrupt")
                    approval = await self._approvals.bind_interrupt(
                        session,
                        payload["approval_id"],
                        item.id,
                        **approval_turn,
                        **TurnContinuation.capture(context, collector, terms).to_details(),
                    )
                    yield {"type": "approval", "approval": redact_run_payload(approval, terms)}
                if checkpoint is not None:
                    checkpoint.cancel()
                    await asyncio.gather(checkpoint, return_exceptions=True)
                    await save_partial(status="paused")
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
            if checkpoint is not None:
                checkpoint.cancel()
                await asyncio.gather(checkpoint, return_exceptions=True)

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
        if getattr(self._manager, "_checkpointer", None) is not None and hasattr(agent, "aget_state"):
            try:
                snapshot = await agent.aget_state(config)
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
