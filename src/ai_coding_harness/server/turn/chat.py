"""Prepare a new chat turn and delegate graph execution."""

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from typing import Any

from ai_coding_harness.agent.memory_state import manual_memory_target
from ai_coding_harness.agent.profiles import profile_for
from ai_coding_harness.agent.turn_context import TurnAccounting, TurnContext
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database
from ai_coding_harness.safety.credential_pii import (
    credential_detector,
    credential_terms,
    redact_credentials,
)
from ai_coding_harness.safety.redact import redact
from ai_coding_harness.server.intent import (
    SOURCE_CLARIFY_CHOICE,
    IntentDecision,
)
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.server.session_branch import inherited_checkpoint_messages
from ai_coding_harness.session.manager import (
    Session,
    SessionManager,
    WorkspaceError,
)

logger = logging.getLogger(__name__)

from .clarify import TurnClarifications
from .common import (
    WORKSPACE_ERROR_MESSAGE,
)
from .intent import TurnIntent
from .pull_sync import TurnPullSync, sync_result
from .records import TurnRecords
from .runner import TurnExecutor


class ChatTurn:
    """Handle a new request, including short-circuits before any graph run."""

    def __init__(
            self,
            *,
            settings: Settings,
            database: Database,
            manager: SessionManager,
            intents: TurnIntent,
            clarifications: TurnClarifications,
            records: TurnRecords,
            executor: TurnExecutor,
    ) -> None:
        self._settings = settings
        self._database = database
        self._manager = manager
        self._intents = intents
        self._clarifications = clarifications
        self._records = records
        self._executor = executor
        self._pull_sync = TurnPullSync(database, manager)
        self._runs = OrderedDict()

    def _claim_turn(self, session) -> bool:
        if not getattr(session, "user_id", None) or not getattr(session, "repositories", None):
            return False
        if getattr(session, "runtime_settings", None) and session.runtime_settings.user_id != session.user_id:
            return False
        logical_id = current_logical_run.get()
        if logical_id:
            key = (session.db_id, logical_id)
            if key in self._runs:
                return False
            self._runs[key] = None
            if len(self._runs) > 1024:
                self._runs.popitem(last=False)
        return True

    async def chat(
            self,
            session: Session,
            message: str,
            *,
            clarification_id: str | None = None,
            answers: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """处理用户消息。

        事件形如 ``{"type": "ai"|"tool"|"plan"|"done"|"error", ...}``，
        由 API 层序列化为 SSE。

        出口（进状态前、落日志前、下发前、直接执行返回前）各拦一道，词表在这里算一次，
        按会话取 —— 令牌是每会话一份，不能进模块级常量。
        消息中的凭据在意图分类和写入会话记录前脱敏。

        会话这个日志维度**不在这里设** —— 设在 ``api/session_lookup.resolve_session``：
        每个会话级请求都从那儿过，连 ``/workspace`` 触发的 provisioning 也算这个会话的日志。
        """
        started_at = time.perf_counter()
        settings = self._manager.settings_for(session)
        terms = credential_terms(settings, session.repo)
        detector = credential_detector(terms)
        message = redact_credentials(message, detector)
        # 结构化选择：先消费 pending；普通消息则立刻让旧澄清失效（用户口径 2026-10-19）。
        chosen: tuple[str, str | None, str] | None = None
        if clarification_id and answers:
            chosen = await self._clarifications.consume(
                session,
                clarification_id=clarification_id,
                answers=answers,
            )
            if chosen is None:
                if not message.strip():
                    yield {"type": "error", "error": "这次澄清已失效，请重新描述。"}
                    yield {"type": "done"}
                    return
                await self._clarifications.clear(session)
        else:
            await self._clarifications.clear(session)
        user_id = getattr(session, "user_id", None)
        request = await self._intents.load_context(session, terms=terms)
        request.dialogue = [
            {**item, "content": redact_credentials(item["content"], detector)} for item in request.dialogue
        ]
        accounting = TurnAccounting()
        chosen_intent = None
        record_content = message
        if chosen is not None:
            message, chosen_intent, chosen_label = chosen
            message = redact_credentials(message, detector)
            record_content = f"选择：{redact_credentials(chosen_label, detector)}"
        if chosen_intent is not None:
            decision = IntentDecision(
                chosen_intent,
                SOURCE_CLARIFY_CHOICE,
                "用户选择了澄清候选",
            )
        else:
            decision = await self._intents.detect(
                message,
                request,
                user_id=user_id,
                accounting=accounting,
            )
        record_extra = {
            "intent": decision.intent,
            "intent_source": decision.source,
        }
        reason = decision.reason
        clarification = {"reason": reason} if decision.needs_clarification else None
        intent = decision.intent
        logger.info("意图分析：intent=%s source=%s 理由=%s public_id=%s",
                    intent, decision.source, reason or "-", session.public_id)
        # 记录session_records， session_record_detail中user_type=user的聊天
        await self._records.record(
            session,
            type="user",
            summary=record_content[:200],
            content=record_content,
            extra=record_extra,
        )
        if not session.title:
            await self._records.name_session(session, message)

        request.message = message
        # 工作区到这一跳才准备：拒收的消息上面就 return 了，不会白建一个容器
        try:
            runtime = await self._manager.ensure_runtime(session)
        except WorkspaceError:
            yield {"type": "error", "error": WORKSPACE_ERROR_MESSAGE}
            yield {"type": "done"}
            return
        context = TurnContext(session, runtime, request, accounting)
        if intent == "coding":
            context.memory_refresh.manual_target = manual_memory_target(message, session.repositories.values())
        if intent in {"coding", "plan", "qa"} and self._claim_turn(session):
            async def refresh_memory():
                return await self._manager.repository_memory.refresh_changed(
                    session, runtime, profile_for(intent).form, turn=context, on_publish=context.events.memory_changed,
                )

            pulls, memory = await asyncio.gather(self._pull_sync.run(session), refresh_memory(), return_exceptions=True)
            repositories = {b.repository_id for b in session.repositories.values()}
            if isinstance(pulls, dict):
                context.pull_sync = pulls
            else:
                context.pull_sync = {rid: sync_result("unavailable") for rid in repositories}
                logger.warning("本轮 PR 核验不可用")
            for notification in context.events.drain():
                yield notification
            if not isinstance(memory, dict):
                for rid in repositories:
                    if rid != context.memory_refresh.manual_target:
                        context.memory_refresh.unavailable(rid)
                logger.warning("本轮仓库记忆检查不可用")
        paused = False
        try:
            agent = self._manager.get_agent(runtime, session, profile_for(intent))
            inherited = await inherited_checkpoint_messages(self._database, self._manager, session.db_id)
            if inherited:
                snapshot = await agent.aget_state({"configurable": {"thread_id": self._manager.thread_id(session)}})
                if snapshot.values.get("messages"):
                    inherited = []
            async for event in self._executor.execute(
                context, intent, terms,
                agent=agent,
                graph_input={"messages": [*inherited, {"role": "user", "content": message}]},
                clarification=clarification,
                started_at=started_at,
            ):
                paused |= event["type"] == "approval"
                yield event
            if paused:
                return
        except Exception as exc:
            # exception() 自带堆栈，别再把 exc 塞进 msg（TRY401）
            logger.exception("处理失败")
            # 异常文本可能夹带原始输出（工具报错里常把返回值整段带上）
            yield {"type": "error", "error": redact(str(exc), terms)}
        yield {"type": "done"}
