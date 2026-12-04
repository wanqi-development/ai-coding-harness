"""Persist and resume Git approvals for checkpointed turns."""

from __future__ import annotations

from collections.abc import AsyncIterator
from functools import partial
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage
from langgraph.types import Command

from ai_coding_harness.agent.profiles import profile_for_resume
from ai_coding_harness.agent.turn_state import PrReviewTarget, TurnState
from ai_coding_harness.core.delivery_policy import DeliveryPreference, DeliveryRequest
from ai_coding_harness.db import dao
from ai_coding_harness.db.dao import git_approvals
from ai_coding_harness.db.models import GitApproval
from ai_coding_harness.safety.redact import redact, secret_terms
from ai_coding_harness.server.intent import TASK_TYPES
from ai_coding_harness.session.manager import Session
from ai_coding_harness.tools.delivery import DeliveryCandidate, DeliveryTurn, GitCandidate
from ai_coding_harness.tools.review import cleanup_pr_review_snapshots


class TurnApprovalMixin:
    async def _approval_payload(self, db, row: GitApproval) -> dict[str, Any]:
        payload = dao.approval_payload(row)
        if plan_id := git_approvals.paused_git_plan_id(row):
            plan = await dao.get_plan(db, session_id=row.session_id, plan_id=plan_id)
            if plan is not None and plan.status == "executing":
                payload["options"] = [*payload["options"], {
                    "id": git_approvals.REQUEST_PLAN_CLOSE,
                    "label": f"放弃方案 #{plan_id}…",
                    "description": "进入方案关闭确认。",
                    "tone": "neutral",
                }]
        return payload

    async def _bind_git_interrupt(
        self, session: Session, approval_id: str, interrupt_id: str,
        *, thread_id: str | None = None, **continuation: Any,
    ) -> dict[str, Any]:
        async with self._db.session() as db:
            row = await dao.get_approval(db, session_id=session.db_id, approval_id=approval_id)
            if row is None:
                raise RuntimeError("Git approval disappeared before checkpointing")
            row.details = {
                **row.details,
                "_turn": {**(row.details.get("_turn") or {}), **continuation},
                "_interrupt_id": interrupt_id,
                "_resume_thread": thread_id or self._manager.thread_id(session),
            }
            await db.flush()
            return await self._approval_payload(db, row)

    async def pending_git_approval(self, session: Session) -> dict[str, Any] | None:
        async with self._db.session() as db:
            row = await dao.resumable_approval(db, session_id=session.db_id)
            if row is None or not row.details.get("_interrupt_id"):
                return None
            payload = await self._approval_payload(db, row)
        terms = secret_terms(
            session.repo.token,
            *self._settings.code_platform_secret_values(),
            *self._settings.model_secret_values(),
        )
        from .runner import _redact_run_payload

        return _redact_run_payload(payload, terms)

    async def _finish_git_resume(self, session: Session, approval_id: str) -> None:
        async with self._db.session() as db:
            row = await dao.get_approval(db, session_id=session.db_id, approval_id=approval_id)
            if row is not None:
                row.details = {**row.details, "_resume_finished": "yes"}

    async def resume_git_approval(
        self, session: Session, approval_id: str, choice: str
    ) -> AsyncIterator[dict[str, Any]]:
        async with self._db.session() as db:
            row = await dao.get_approval(db, session_id=session.db_id, approval_id=approval_id)
            details = dict(row.details) if row is not None else {}
            git_plan_id = git_approvals.paused_git_plan_id(row) if row is not None else None
            plan_id = details.get("plan_id") if row is not None and row.action == git_approvals.PLAN_DELETE_ACTION else None
        if choice == git_approvals.REQUEST_PLAN_CLOSE:
            if git_plan_id is None:
                yield {"type": "error", "error": "这条审批已失效，或没有对应的执行方案。"}
                yield {"type": "done"}
            else:
                async for event in self._run_paused_plan_close(session, git_plan_id, approval_id):
                    yield event
            return
        if plan_id is not None and (git_id := details.get("_git_approval_id")) and not details.get("_resume_finished"):
            async for event in self._run_paused_plan_close(
                session, plan_id, git_id, confirmation=(approval_id, choice, details),
            ):
                yield event
            return
        turn = details.get("_turn")
        interrupt_id = details.get("_interrupt_id")
        thread_id = self._manager.thread_id(session)
        if (
            not turn or not interrupt_id or details.get("_resume_finished")
            or details.get("_resume_thread", details.get("thread_id")) != thread_id
        ):
            yield {"type": "error", "error": "审批已失效或对应的轮次不存在。"}
            yield {"type": "done"}
            return
        runtime = await self._manager.ensure_runtime(session)
        intent = turn["intent"]
        profile = profile_for_resume(intent, turn.get("agent_form"))
        agent = self._manager.get_agent(runtime, session, profile)
        snapshot = await agent.aget_state({"configurable": {"thread_id": thread_id}})
        if not any(
            item.id == interrupt_id
            and isinstance(item.value, dict)
            and item.value.get("approval_id") == approval_id
            for item in snapshot.interrupts
        ):
            await self._finish_git_resume(session, approval_id)
            yield {"type": "error", "error": "审批对应的中断已结束。"}
            yield {"type": "done"}
            return
        async with self._db.session() as db:
            row = await dao.resolve_approval(
                db, session_id=session.db_id, approval_id=approval_id, choice=choice
            )
            decision = row.choice if row is not None and row.status != "expired" else None

        message = turn["message"]
        saved = dict(turn.get("state") or {})
        saved.pop("open_prs", None)
        saved.pop("pr_state_known", None)
        attempts = saved.pop("tool_attempts", 0)
        attempt_ids = set(saved.pop("tool_attempt_ids", []))
        repeat_ids = set(saved.pop("repeat_call_ids", []))
        budget_notified = set(saved.pop("tool_budget_notified", []))
        counts = saved.pop("counts", {})
        handoffs = saved.pop("handoffs", 0)
        handoff_approval = saved.pop("handoff_approval", None)
        snapshot_dirs = saved.pop("review_snapshot_dirs", [])
        last_validation = saved.pop("last_validation", None)
        runtime_state = saved.pop("runtime_state", {})
        review_targets = saved.pop("review_targets", {})
        delivery = saved.pop("delivery", None)
        state = TurnState(
            message=message,
            repeats=self._settings.loop_guard_repeats,
            tool_call_limit=self._settings.turn_tool_call_limit,
            tool_call_warning=self._settings.turn_tool_call_warning,
            allowed_intents=TASK_TYPES,
            rejudge=partial(self._rejudge_intent, session=session, allowed_intents=TASK_TYPES),
            **saved,
        )
        state.tool_attempts = attempts
        state.tool_attempt_ids = attempt_ids
        state.repeat_call_ids = repeat_ids
        state.replaying_tool_attempts = attempt_ids.copy()
        state.replaying_repeat_calls = repeat_ids.copy()
        state.tool_budget_notified = budget_notified
        state._counts = counts
        state._handoffs = handoffs
        state.handoff_approval = handoff_approval
        state.review_snapshot_dirs.update(snapshot_dirs)
        state.last_validation = last_validation
        for name, value in runtime_state.items():
            if hasattr(state, name):
                setattr(state, name, value)
        state.review_targets = {
            int(key): PrReviewTarget(**target) for key, target in review_targets.items()
        }
        if delivery is not None:
            delivery = dict(delivery)
            # Git approvals saved by older graphs may still contain these dispatch markers.
            delivery.pop("review_todo_id", None)
            delivery.pop("review_started_id", None)
            candidate = delivery.pop("candidate")
            if candidate is not None:
                candidate = DeliveryCandidate(**{**candidate, "git": GitCandidate(**candidate["git"])})
            request = DeliveryRequest(**delivery.pop("request"))
            preferences = tuple(DeliveryPreference(**p) for p in delivery.pop("preferences"))
            state.delivery = DeliveryTurn(
                **delivery, request=request, preferences=preferences,
                candidate=candidate,
                review_snapshot_dirs=state.review_snapshot_dirs,
            )
        state.validation_backend = runtime.backend
        state.validation_repo_dir = (
            f"{self._settings.sandbox_project_dir.rstrip('/')}/{session.repo.repo}"
        )
        terms = secret_terms(
            session.repo.token,
            *self._settings.code_platform_secret_values(),
            *self._settings.model_secret_values(),
        )
        paused = False
        try:
            async for event in self._run_agent(
                session, runtime, message, intent, terms,
                state=state,
                clarification=turn.get("clarification"),
                initial_pr_refs=turn.get("pr_refs"),
                continuation=turn,
                profile=profile,
                resume=Command(resume={
                    interrupt_id: {"approval_id": approval_id, "choice": decision}
                }),
            ):
                paused |= event["type"] == "approval"
                yield event
            await self._finish_git_resume(session, approval_id)
            if paused:
                return
        finally:
            if not paused and state.review_snapshot_dirs:
                await cleanup_pr_review_snapshots(runtime.backend, state)
        yield {"type": "done"}

    async def _run_paused_plan_close(
        self, session: Session, plan_id: int, git_id: str,
        *, confirmation: tuple[str, str, dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        # Keep the original Git checkpoint intact until deletePlan commits.
        thread_id = f"{self._manager.thread_id(session)}:plan-close:{git_id}"
        state = TurnState()
        config = {"configurable": {
            "thread_id": thread_id, "turn_state": state,
            "allow_stopped_plan_close": True, "plan_close_git_approval": git_id,
        }}
        graph = self._manager.plan_close_graph(session)
        if confirmation is None:
            async with self._db.session() as db:
                plan = await dao.get_plan(db, session_id=session.db_id, plan_id=plan_id)
            if plan is None or plan.status != "executing":
                yield {"type": "error", "error": "待关闭的方案状态已变化。"}
                if pending := await self.pending_git_approval(session):
                    yield {"type": "approval", "approval": pending}
                yield {"type": "done"}
                return
            # A fresh tool ID allows retry after a previous denial.
            graph_input = {"messages": [AIMessage(content="", tool_calls=[{
                "id": str(uuid4()), "name": git_approvals.PLAN_DELETE_ACTION,
                "args": {"plan_id": plan_id}, "type": "tool_call",
            }])]}
        else:
            approval_id, choice, details = confirmation
            interrupt_id = details.get("_interrupt_id")
            snapshot = await graph.aget_state(config)
            if details.get("_resume_thread") != thread_id or not any(
                item.id == interrupt_id and item.value.get("approval_id") == approval_id
                for item in snapshot.interrupts
            ):
                await self._finish_git_resume(session, approval_id)
                yield {"type": "error", "error": "方案关闭确认已失效。"}
                yield {"type": "done"}
                return
            async with self._db.session() as db:
                row = await dao.resolve_approval(db, session_id=session.db_id, approval_id=approval_id, choice=choice)
                decision = row.choice if row is not None and row.status != "expired" else None
            graph_input = Command(resume={interrupt_id: {"approval_id": approval_id, "choice": decision}})

        result = await graph.ainvoke(graph_input, config)
        snapshot = await graph.aget_state(config)
        if snapshot.interrupts:
            for item in snapshot.interrupts:
                await self._bind_git_interrupt(
                    session, item.value["approval_id"], item.id, thread_id=thread_id,
                )
            yield {"type": "approval", "approval": await self.pending_git_approval(session)}
            yield {"type": "done", "paused": True}
            return

        if confirmation is not None:
            await self._finish_git_resume(session, confirmation[0])
        terms = secret_terms(
            session.repo.token, *self._settings.code_platform_secret_values(),
            *self._settings.model_secret_values(),
        )
        reply = redact(result["messages"][-1].text, terms)
        await self._record(session, type="assistant", summary=reply[:200], content=reply)
        yield {"type": "ai", "content": reply}
        for closed_plan_id in state.closed_plan_ids:
            yield {"type": "plan_closed", "plan_id": closed_plan_id}
        if pending := await self.pending_git_approval(session):
            yield {"type": "approval", "approval": pending}
        yield {"type": "done"}
