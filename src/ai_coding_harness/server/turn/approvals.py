"""Persist and resume Git approvals for checkpointed turns."""

from __future__ import annotations

from collections.abc import AsyncIterator
from functools import partial
from typing import Any

from langgraph.types import Command

from ai_coding_harness.agent.profiles import profile_for
from ai_coding_harness.agent.turn_state import PrReviewTarget, TurnState
from ai_coding_harness.core.delivery_policy import DeliveryPreference, DeliveryRequest
from ai_coding_harness.db import dao
from ai_coding_harness.safety.redact import secret_terms
from ai_coding_harness.server.intent import TASK_TYPES
from ai_coding_harness.session.manager import Session
from ai_coding_harness.tools.delivery import DeliveryCandidate, DeliveryTurn, GitCandidate
from ai_coding_harness.tools.review import cleanup_pr_review_snapshots


class TurnApprovalMixin:
    async def _bind_git_interrupt(
        self, session: Session, approval_id: str, interrupt_id: str, **continuation: Any
    ) -> dict[str, Any]:
        async with self._db.session() as db:
            row = await dao.get_approval(db, session_id=session.db_id, approval_id=approval_id)
            if row is None:
                raise RuntimeError("Git approval disappeared before checkpointing")
            row.details = {
                **row.details,
                "_turn": {**(row.details.get("_turn") or {}), **continuation},
                "_interrupt_id": interrupt_id,
                "_resume_thread": self._manager.thread_id(session),
            }
            await db.flush()
            return dao.approval_payload(row)

    async def pending_git_approval(self, session: Session) -> dict[str, Any] | None:
        async with self._db.session() as db:
            row = await dao.resumable_approval(db, session_id=session.db_id)
            if row is None or not row.details.get("_interrupt_id"):
                return None
            payload = dao.approval_payload(row)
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
        turn = details.get("_turn")
        interrupt_id = details.get("_interrupt_id")
        thread_id = self._manager.thread_id(session)
        if not turn or not interrupt_id or details.get("_resume_thread", details.get("thread_id")) != thread_id:
            yield {"type": "error", "error": "审批已失效或对应的轮次不存在。"}
            yield {"type": "done"}
            return
        runtime = await self._manager.ensure_runtime(session)
        intent = turn["intent"]
        profile = profile_for(intent)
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
                resume=Command(resume={
                    interrupt_id: {"approval_id": approval_id, "choice": decision}
                }),
            ):
                paused |= event["type"] == "approval"
                yield event
            await self._finish_git_resume(session, approval_id)
            if paused:
                return
            if profile.can_deliver:
                await self._refresh_repo_memory(session, runtime)
        finally:
            if not paused and state.review_snapshot_dirs:
                await cleanup_pr_review_snapshots(runtime.backend, state)
        yield {"type": "done"}
