"""Prepare a new chat turn and delegate graph execution."""

import logging
import time
from collections.abc import AsyncIterator
from functools import partial
from typing import Any

from ai_coding_harness.agent.turn_state import TurnAccounting, TurnState
from ai_coding_harness.config import Settings
from ai_coding_harness.db import Database, dao
from ai_coding_harness.safety.redact import (
    detect_credential,
    redact,
    secret_terms,
)
from ai_coding_harness.server.intent import (
    SOURCE_CLARIFY_CHOICE,
    SOURCE_LLM,
    TASK_TYPES,
    IntentDecision,
    clarification_decision,
)
from ai_coding_harness.session.manager import (
    Session,
    SessionManager,
    WorkspaceError,
)
from ai_coding_harness.tools.review import cleanup_pr_review_snapshots

logger = logging.getLogger(__name__)

from .clarify import TurnClarifications
from .common import (
    WORKSPACE_ERROR_MESSAGE,
    credential_refusal,
)
from .intent import TurnIntent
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
        self._db = database
        self._manager = manager
        self._intents = intents
        self._clarifications = clarifications
        self._records = records
        self._executor = executor

    async def chat(
        self,
        session: Session,
        message: str,
        *,
        clarification_id: str | None = None,
        choice: int | str | None = None,
        answers: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """处理用户消息。

        事件形如 ``{"type": "ai"|"tool"|"plan"|"done"|"error", ...}``，
        由 API 层序列化为 SSE。

        出口（进状态前、落日志前、下发前、直接执行返回前）各拦一道，词表在这里算一次，
        按会话取 —— 令牌是每会话一份，不能进模块级常量。此外入口先做一次**拒收**：
        消息里含凭据就整条不收，凭据连模型都不发（见 ``detect_credential``）。

        会话这个日志维度**不在这里设** —— 设在 ``api/session_lookup.resolve_session``：
        每个会话级请求都从那儿过，连 ``/workspace`` 触发的 provisioning 也算这个会话的日志。
        """
        started_at = time.perf_counter()
        terms = secret_terms(
            session.repo.token,
            # 两家平台的令牌都可能被模型复述（设置页配的那份）
            *self._settings.code_platform_secret_values(),
            # 模型凭据也进词表（2026-10-13）：库里/界面配的 key 同样不该出现在日志与记录里
            *self._settings.model_secret_values(),
        )
        # 结构化选择：先消费 pending；普通消息则立刻让旧澄清失效（用户口径 2026-10-19）。
        chosen: tuple[str, str, str] | None = None
        if clarification_id and (answers or choice is not None) and str(choice) != "other":
            chosen = await self._clarifications.consume(
                session,
                clarification_id=clarification_id,
                choice=choice,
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
        label = detect_credential(message, terms)
        if label is not None:
            # 拒收在建模之前：意图分类那一跳也会把消息发给模型，晚一步就白拦了
            await self._reject_credential(session, message, label, terms)
            yield {"type": "ai", "content": credential_refusal(label)}
            yield {"type": "done"}
            return
        user_id = getattr(session, "user_id", None)
        context = await self._intents.load_context(session)
        history = context.history
        previous_reply = context.previous_reply
        previous_intent = context.previous_intent
        dialogue = context.dialogue
        active_work: dict[str, Any] | None = None
        if user_id is not None:
            scope = dao.WorkTaskScope(
                user_id=user_id,
                git_platform=session.repo.platform.value,
                owner=session.repo.owner,
                repo=session.repo.repo,
                session_id=session.db_id,
            )
            try:
                async with self._db.session() as db:
                    current_task = await dao.active_work_task(db, scope=scope)
                    if current_task is not None:
                        active_work = dao.work_task_payload(*current_task)
            except Exception:
                logger.exception("读取当前代码任务失败（本轮仍继续）")
        accounting = TurnAccounting()
        confirmed_plan_id = None
        target = None
        if chosen is not None:
            message, chosen_intent, chosen_label = chosen
            decision = IntentDecision(
                chosen_intent,
                SOURCE_CLARIFY_CHOICE,
                "用户选择了澄清候选",
            )
        else:
            decision = await self._intents.detect(
                message,
                history,
                previous_reply,
                previous_intent,
                dialogue,
                allowed_intents=TASK_TYPES,
                user_id=user_id,
                accounting=accounting,
            )
        chooser = getattr(self._intents, "choose_task_target", None)
        if decision.intent in {"coding", "plan"} and chooser is not None:
            try:
                target = await chooser(
                    session, message, dialogue,
                    fallback_model=lambda: self._manager._model_for("orchestrate", user_id),
                )
                if target.action == "clarify":
                    raise ValueError("请明确本轮要处理的方案编号，或仓库和 PR 编号。")
                if target.action in {"execute_plan", "resume_plan"}:
                    confirmed_plan_id = await self._records.confirm_plan_target(
                        session, target.plan_id, resume=target.action == "resume_plan",
                    )
                elif target.action == "deliver_plan":
                    confirmed_plan_id = target.plan_id
                if target.action != "none":
                    decision = IntentDecision("coding", SOURCE_LLM, "模型选定本轮方案或 PR")
            except Exception as exc:
                logger.warning("未能绑定本轮工作目标", exc_info=True)
                safe = str(exc) if isinstance(exc, ValueError) and not hasattr(exc, "errors") else ""
                yield {"type": "error", "error": redact(safe, terms) or "无法确认本轮工作目标，未装配写入工具。"}
                yield {"type": "done"}
                return
        # 低置信度：先转 qa 向用户确认，避免拿一个猜出来的形态直接干活。
        clarification: dict[str, Any] | None = None
        if (
            clarified := clarification_decision(decision, self._settings.intent_clarify_confidence)
        ) is not None:
            decision = clarified
            clarification = {
                "confidence": clarified.confidence,
                "candidates": list(clarified.candidates),
            }
        intent = decision.intent
        logger.info(
            "意图分析：intent=%s source=%s 理由=%s public_id=%s",
            intent,
            decision.source,
            decision.reason or "-",
            session.public_id,
        )
        if chosen is not None:
            record_content = f"选择：{chosen_label}"
            record_extra = {
                "intent": intent,
                "intent_source": SOURCE_CLARIFY_CHOICE,
            }
        else:
            record_content = message
            record_extra = {
                "intent": intent,
                "intent_source": decision.source,
            }
        await self._records.record(
            session,
            type="user",
            summary=record_content[:200],
            content=record_content,
            extra=record_extra,
        )
        await self._records.name_session(session, message)

        # 每轮一份运行时状态：循环守卫拿它数重复，``handoffTask`` 拿它重判意图并把原话
        # 交给另一个形态（分类模型与超时都在这一层，所以回调也从这里给）。
        # 智能体是长期存活对象，逐轮变化的东西只能经 config 注入。
        state = TurnState(
            message=message,
            history=history,
            repeats=self._settings.loop_guard_repeats,
            tool_call_limit=self._settings.turn_tool_call_limit,
            tool_call_warning=self._settings.turn_tool_call_warning,
            allowed_intents=TASK_TYPES,
            plan_id=confirmed_plan_id,
            confirmed_plan_id=confirmed_plan_id,
            work_task_payload=active_work if target is None or target.action == "none" else None,
            accounting=accounting,
            # 回调契约是 (message, history)：把 session 与「助手上一轮末尾」先绑进去，
            # 让重判也能看到「用户在回答哪个问题」（不绑的话它只看得到用户那几句）。
            rejudge=partial(
                self._intents.rejudge,
                accounting=accounting,
                session=session,
                previous_reply=previous_reply,
                previous_intent=previous_intent,
                dialogue=dialogue,
                allowed_intents=TASK_TYPES,
            ),
        )
        try:
            # 工作区到这一跳才准备：拒收的消息上面就 return 了，不会白建一个容器
            runtime = await self._manager.ensure_runtime(session)
        except WorkspaceError as exc:
            logger.error(
                "代码工作区不可用：public_id=%s 原因=%s",
                session.public_id,
                redact(str(exc), terms),
            )
            yield {"type": "error", "error": WORKSPACE_ERROR_MESSAGE}
            yield {"type": "done"}
            return
        if intent == "coding" and target is not None and target.action != "none":
            try:
                if target.action == "resume_pr":
                    session, runtime = await self._manager.prepare_pull_execution(
                        session, runtime, number=target.pr_number, binding_id=target.session_repo_id,
                        requirement=message,
                    )
                    state.execution_pr_number = target.pr_number
                else:
                    state.delivery_only = target.action == "deliver_plan"
                    session, runtime = await self._manager.prepare_plan_execution(
                        session, runtime, confirmed_plan_id,
                        expected_binding=target.session_repo_id,
                        delivery_only=state.delivery_only,
                    )
                    state.execution_plan_id = confirmed_plan_id
                state.execution_session_repo_id = runtime.session_repo_id
                if user_id is None:
                    raise ValueError("工作目标缺少所属用户，不能绑定任务。")
                scope = dao.WorkTaskScope(
                    user_id, session.repo.platform.value, session.repo.owner, session.repo.repo,
                    plan_id=runtime.plan_id, session_id=session.db_id,
                    pull_request_id=runtime.pull_request_id,
                )
                async with self._db.session() as db:
                    task = await dao.active_work_task(db, scope=scope)
                    if task is None and target.action in {"execute_plan", "resume_plan"}:
                        created = await dao.create_work_task(
                            db, scope=scope, title=f"方案 #{confirmed_plan_id}",
                            requirement_summary=message, branch=runtime.branch, base_ref=runtime.base_ref,
                        )
                        task = (created, [])
                    if task is None:
                        raise ValueError("找不到与当前工作区匹配的任务，未执行交付。")
                    if (task[0].branch, task[0].base_ref) != (runtime.branch, runtime.base_ref):
                        raise ValueError("任务分支与当前工作区不匹配。")
                    state.work_task_id = task[0].id
                    state.work_task_payload = dao.work_task_payload(*task)
                    if runtime.pull_request_id is not None:
                        state.pr_refs = {"head": runtime.branch, "base": runtime.base_ref}
            except Exception as exc:
                logger.warning("绑定任务工作区失败", exc_info=True)
                yield {"type": "error", "error": (
                    redact(str(exc), terms) if isinstance(exc, ValueError) else "无法安全准备目标工作区。"
                )}
                yield {"type": "done"}
                return
        state.validation_backend = getattr(runtime, "backend", None)
        state.validation_repo_dir = getattr(runtime, "repo_dir", None) or (
            f"{self._settings.sandbox_project_dir.rstrip('/')}/{session.repo.repo}"
        )

        paused = False
        try:
            async for event in self._executor.execute(
                session,
                runtime,
                message,
                intent,
                terms,
                state=state,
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
        finally:
            if not paused and state.review_snapshot_dirs:
                try:
                    await cleanup_pr_review_snapshots(runtime.backend, state)
                except Exception:
                    logger.exception("回收 PR 审查快照失败")
        yield {"type": "done"}

    async def _reject_credential(
        self, session: Session, message: str, label: str, terms: tuple[str, ...]
    ) -> None:
        """拒收含凭据的消息，并把这次拒收留痕。

        原文不进 Postgres、不进日志、不进模型：落库的是脱敏版，``extra`` 里只留类别名。
        也**不调** ``_name_session`` —— 首条消息会变成会话标题写进库，那等于给凭据留了后门。
        """
        safe = redact(message, terms)
        await self._records.record(
            session,
            type="user",
            summary=safe[:200],
            content=safe,
            extra={"intent": "rejected", "credential": label},
        )
        notice = credential_refusal(label)
        await self._records.record(
            session,
            type="assistant",
            summary=notice,
            content=notice,
            extra={"rejected": label},
        )
