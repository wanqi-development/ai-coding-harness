"""Persist normal and interrupted turn results and emit the final frames."""

import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from ai_coding_harness.agent.clarification import clarification_fallback_text, parse_clarification
from ai_coding_harness.agent.guard_state import TurnStop
from ai_coding_harness.agent.middleware.logging import log_turn_calls
from ai_coding_harness.observability.logging import MAIN_AGENT
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.manager import SessionManager

from .changes import TurnChanges
from .clarify import TurnClarifications
from .execution import TurnExecution
from .graph_runner import TurnGraphState
from .records import TurnRecords
from .usage import TurnUsage

logger = logging.getLogger(__name__)


def _elapsed_ms(started_at: float) -> int:
    return max(0, round((time.perf_counter() - started_at) * 1000))


def _round_deliveries(context):
    for binding_id, state in context.repository_pr.items():
        for (repo_id, number), delivery in state.deliveries.items():
            binding = context.session.get_repository(binding_id)
            if binding.repository_id == repo_id:
                yield binding_id, {**delivery, "session_repo_id": binding_id, "repository_id": repo_id,
                                   "repository": binding.full_name, "pr_number": number}
        if state.refs and not state.deliveries:
            yield binding_id, {"refs": state.refs, "pr_number": state.number}
    if context.pr.refs:
        yield None, {"refs": context.pr.refs, "pr_number": context.pr.number}


class TurnFinalizer:
    def __init__(
        self,
        *,
        manager: SessionManager,
        changes: TurnChanges,
        clarifications: TurnClarifications,
        records: TurnRecords,
        usage: TurnUsage,
    ) -> None:
        self._manager = manager
        self._changes = changes
        self._clarifications = clarifications
        self._records = records
        self._usage = usage

    async def _delivery_records(self, context, *, compare=True):
        deliveries, diffs = [], []
        for key, delivery in _round_deliveries(context):
            deliveries.append(delivery)
            if not compare:
                continue
            scoped = context.session.for_repository(key) if key is not None else context.session
            changes = await self._changes.for_round(scoped, delivery["refs"])
            if changes is not None:
                if "repository_id" in delivery:
                    changes = {**changes, **{k: v for k, v in delivery.items() if k != "refs"}}
                diffs.append(changes)
        # Preserve the single-diff shape for existing history and resource viewers.
        if len(diffs) > 1:
            return deliveries, {**diffs[0], "additional": diffs[1:]}
        return deliveries, diffs[0] if diffs else None

    async def record_interrupted(
        self,
        execution: TurnExecution,
        graph: TurnGraphState,
        *,
        started_at: float,
        exc: Exception | None = None,
        stop: TurnStop | None = None,
    ) -> dict[str, Any] | None:
        context, intent, terms = execution.context, execution.intent, execution.terms
        session = context.session
        log_turn_calls(context.accounting, interrupted=True)
        result = graph.collector.snapshot()
        progress = result.progress
        if stop is not None and result.text:
            progress.append(result.text)
        usage = self._usage.snapshot(
            session, intent, graph.collector.run_log, accounting=context.accounting,
            interrupted=True, model_role=graph.profile.form,
        )
        deliveries, changes = await self._delivery_records(context, compare=exc is not None or stop is not None)
        self._usage.log_cost(session, intent, usage, chars=len(result.text))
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
            deliveries=deliveries,
            elapsed_ms=_elapsed_ms(started_at),
        )
        return changes

    async def finish(
        self,
        execution: TurnExecution,
        graph: TurnGraphState,
        *,
        started_at: float,
        original_message: str,
        clarification_requested: bool,
    ) -> AsyncIterator[dict[str, Any]]:
        context, intent, terms = execution.context, execution.intent, execution.terms
        if (stop := context.guard.aborted) is not None:
            changes = await self.record_interrupted(execution, graph, started_at=started_at, stop=stop)
            if changes is not None:
                yield {"type": "changes", "changes": changes}
            yield {"type": "ai", "content": stop.marker}
            return

        session = context.session
        result = graph.collector.snapshot()
        text = result.text
        clarification_frame = None
        if clarification_requested:
            text, clarification_frame = await self._resolve_clarification(session, original_message, text)
        if clarification_frame is None and not text.strip():
            text = await self._empty_reply(execution, graph, result.progress)
        logger.info(
            "智能体完成：public_id=%s intent=%s 工具请求 %d 次 / 输出 %d 字",
            session.public_id, intent, context.guard.tool_attempts, len(text),
            extra={"agent": MAIN_AGENT},
        )
        usage = self._usage.snapshot(
            session, intent, graph.collector.run_log, accounting=context.accounting, model_role=graph.profile.form,
        )
        self._usage.log_cost(session, intent, usage, chars=len(text))
        extra: dict[str, Any] = {"intent": intent, "usage": usage, "elapsed_ms": _elapsed_ms(started_at)}
        if clarification_frame is not None:
            extra["clarification"] = clarification_frame
        if clarification_frame is None and (parts := result.record_parts(text, terms)):
            extra["parts"] = parts
        # 「这一轮改了什么」：只有本轮**建过 PR** 才算数（用户口径：这就是「写完 + 提了 PR」的场景）。
        # 算不出来（本地没缓存过这个仓库 / 缺分支）就整块不出现 —— 宁可不显示，也不显示半份。
        deliveries, changes = await self._delivery_records(context)
        if deliveries:
            extra["deliveries"] = deliveries
        if changes is not None:
            extra["changes"] = changes
        if (checkpoint_id := await self._completed_checkpoint_id(graph)) is not None:
            extra["completed_checkpoint_id"] = checkpoint_id
        record_id = await self._records.record(
            session, type="assistant", summary=text[:200], content=text, extra=extra,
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

    async def _empty_reply(
        self, execution: TurnExecution, graph: TurnGraphState, progress: list[str],
    ) -> str:
        """Use this turn's known state when the main agent emits no visible summary."""
        context = execution.context
        logger.warning("主控未输出可见正文，按本轮状态生成回执", extra={"agent": MAIN_AGENT})
        plan_id = (
            (context.task.plan_id if context.task else context.opened_task.get("plan_id"))
            or context.plan.confirmed_plan_id
            or context.plan.plan_id
        )
        plan = None
        if plan_id is not None:
            plan = graph.last_plan
            if plan is None or plan.get("plan_id") != plan_id:
                plan = await self._records.plan_snapshot(context.session, plan_id=plan_id)
        if plan:
            steps = plan.get("steps") or []
            state_text = {
                "awaiting_confirmation": "正在等待确认。",
                "pending": "等待执行。",
                "failed": "已阻塞，尚未完成。",
                "done": "已完成。",
            }.get(plan.get("status"), "在本轮结束时尚未确认完成。")
            result = f"方案 #{plan_id} {state_text}"
            if steps:
                completed = sum(step.get("status") == "done" for step in steps)
                result += f" 已完成 {completed}/{len(steps)} 个步骤。"
            failed = [step for step in steps if step.get("status") == "failed"]
            if failed:
                numbers = [f"#{step['index']}" for step in failed[:10] if type(step.get("index")) is int]
                named = f"（{', '.join(numbers)}）" if numbers else ""
                result += f" 有 {len(failed)} 个步骤未通过{named}。请查看执行记录中的失败原因。"
            if running := sum(step.get("status") == "running" for step in steps):
                result += f" 仍有 {running} 个步骤处于执行中。"
            return result
        labels = [
            f"{item.get('repository', '')} PR #{item['pr_number']}".strip()
            for _, item in _round_deliveries(context) if item["pr_number"] is not None
        ]
        if labels:
            return f"本轮关联 {'、'.join(labels)}，可查看交付记录。"
        if latest := next((part.strip() for part in reversed(progress) if part.strip()), ""):
            return "本轮已结束，最后一条可见进展如下。\n\n" + redact(latest, execution.terms)[:800]
        return "本轮已结束，未取得可确认的执行结论。请查看本轮执行记录。"

    async def _resolve_clarification(
        self, session: Session, original_message: str, text: str,
    ) -> tuple[str, dict[str, Any] | None]:
        parsed = parse_clarification(text)
        if parsed is not None:
            frame = await self._clarifications.save(
                session,
                original_message=original_message,
                question=parsed.question,
                options=[option.as_dict() for option in parsed.options],
                steps=[step.as_dict() for step in parsed.steps],
            )
            if frame is not None:
                return parsed.question, frame
        # 模型没按协议输出 / 落库失败：退回可读文本，绝不把协议 JSON 发给用户。
        return clarification_fallback_text(text, parsed) if text else text, None

    async def _completed_checkpoint_id(self, graph: TurnGraphState) -> str | None:
        if getattr(self._manager, "_checkpointer", None) is None or not hasattr(graph.agent, "aget_state"):
            return None
        try:
            snapshot = await graph.agent.aget_state(graph.config)
            checkpoint_id = (snapshot.config.get("configurable") or {}).get("checkpoint_id")
            if not snapshot.next and isinstance(checkpoint_id, str):
                return checkpoint_id
        except Exception:
            logger.warning("无法记录分支用 checkpoint，保留对话历史", exc_info=True)
        return None
