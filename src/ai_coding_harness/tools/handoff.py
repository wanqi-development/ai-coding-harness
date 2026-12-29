"""Dispatch a request to the Agent form selected from the conversation.

The derived thread keeps the inner checkpoint and stream separate. The turn
state, budget and approval flow are shared with the original request.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import BaseTool, tool
from langgraph.errors import GraphInterrupt
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field

from ai_coding_harness.agent.profiles import QA_FORM, TASK_TYPES, IntentKind, profile_for
from ai_coding_harness.agent.turn_context import TurnContext, current_turn
from ai_coding_harness.core.stream import (
    RUN_EVENT_KIND,
    TODO_EVENT_KIND,
    ToolNames,
    V3Translator,
    call_id_of,
    delegation_id,
    event_name,
    metadata_of,
    method_of,
    namespace_of,
    payload_of,
    run_id_of,
)
from ai_coding_harness.observability.run_log import AgentRunLog
from ai_coding_harness.server.output_run_context import current_logical_run
from ai_coding_harness.tools.context import (
    get_configurable,
    get_redact_terms,
)

if TYPE_CHECKING:
    from ai_coding_harness.config import Settings
    from ai_coding_harness.session.manager import SessionManager

logger = logging.getLogger(__name__)

# 拒绝交接时回给模型的话。都不是错误，是「这件事该你自己做」——
# 所以不给 status="error"（模型据此换做法，而不是当成环境故障）。
NO_STATE = "当前没有轮次上下文，无法交接：请把做不了的原因和已掌握的情况直接讲给用户。"
ALREADY = "本轮无法继续交接，请将已知情况告知用户。"
SAME_FORM = "目标就是当前形态，请在当前形态处理。"
EMPTY_RESULT = (
    "交接的形态这一轮跑完了但没有给出正文。别替它编内容 —— "
    "把已确认的情况讲给用户，并说明这一步没有拿到结果。"
)


@dataclass(frozen=True)
class HandoffContext:
    """交接工具的固定依赖。会话和工作区由本轮 TurnContext 提供。

    ``form`` 是**当前**形态：目标若还是这个形态就不交接（否则内层是同一个装配、
    同一件事，白跑一趟还可能自己套自己）。
    """

    manager: SessionManager
    settings: Settings
    form: str


def _content_text(content: Any) -> str:
    """消息正文：可能是字符串，也可能是内容块列表（两种形态都要认）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                chunks.append(block["text"])
        return "".join(chunks)
    return ""


def final_text(result: Any) -> str:
    """取内层这一轮的最终正文：最后一条**有正文**的 AI 消息。

    内层跑完会带回一整段消息（工具往返都在里面），收尾口径与本轮一致 —— 用户看到的是
    它最后那句话，不是中途的旁白。
    """
    messages = result.get("messages") if isinstance(result, Mapping) else None
    for message in reversed(list(messages or [])):
        if isinstance(message, AIMessage) and (text := _content_text(message.content).strip()):
            return text
    return ""


def _inner_input(
    message: str, dialogue: list[dict[str, str]], *, form: str, reason: str, notes: str
) -> str:
    """内层那一轮的用户消息：原话 + 最近几轮 + 交接说明。

    刻意不让模型转述请求 —— 工具上没有「转述」参数，转述必丢细节。内层跑在自己的线程
    上、看不见本轮之前的历史，所以把最近几条用户消息一并带上（「就按你说的改」这种
    指代要靠它）。
    """
    parts: list[str] = []
    if dialogue:
        recent = "\n".join(f"[{item['role']}] {item['content']}" for item in dialogue)
        parts.append(f"最近对话（由远及近）：\n{recent}")
    parts.append(f"本轮消息：{message}")
    parts.append(
        f"（上面这轮请求原本派给了「{form}」形态，它判断自己做不了，理由是：{reason}。"
        "现在由你接手，把它做完。）"
    )
    if notes:
        parts.append(f"交接补充：{notes}")
    parts.append(
        "接手约束\n"
        "核对用户目标、证据、方案/任务/PR 编号、仓库、授权范围、禁止操作和待确认事项。"
        "交接说明是上下文，任务状态和权限以真实绑定及工具回执为准，交接不新增实施或交付授权。"
        "支持、选 A 等回答只补充原问题。独立新 Bug 修复须先规划，已授权任务范围内回归可续接。"
        "只查原因或先别改时完成诊断后报告，不派发仓库修改。"
        "当前职责内能完成就直接处理，完成后收尾，不因来源形态或缺少信息反复交接。"
    )
    return "\n\n".join(parts)


class HandoffArgs(BaseModel):
    reason: str = Field(description="请求转交的原因和用户明确的目标")
    target_intent: Literal["qa", "plan", "coding"] | None = Field(None, description="目标形态")
    notes: str = Field("", description="上下文、证据、授权范围和限制")


def build_handoff_tools(ctx: HandoffContext) -> list[BaseTool]:
    """构建能力交接工具（绑定当前会话与当前形态）。"""

    @tool(args_schema=HandoffArgs)
    async def handoffTask(
        reason: str,
        target_intent: IntentKind | None = None,
        notes: str = "",
        runtime: ToolRuntime = None,  # type: ignore[assignment]
    ) -> str:
        """把当前请求交给职责匹配的能力形态，保留原目标和授权范围。

        QA 处理现有代码分析、平台执行诊断和问答，Plan 处理新需求澄清及独立新 Bug
        修复规划，Coding 处理项目故障诊断、已确认任务实施和交付。职责匹配且工具
        可用时自己完成。任务类型仍不明确时先核对，功能细节不足的新需求由 Plan 澄清。

        Args:
            target_intent: 根据对话已经确认的目标意图。
            reason: 为什么交给目标形态，说明用户已明确的请求。
            notes: 用户目标、证据、方案/任务/PR 编号、仓库与分支、授权范围、禁止操作及待确认项，不含凭证。
        """
        turn_context = getattr(runtime, "context", None) or current_turn()
        if not isinstance(turn_context, TurnContext):
            return NO_STATE
        handoff = turn_context.handoff
        tool_call_id = getattr(runtime, "tool_call_id", None)
        pending = handoff.pending_for(tool_call_id)
        resuming = pending is not None
        if resuming:
            target_intent = pending["intent"]
        if target_intent not in TASK_TYPES:
            return "请在意图明确后提供目标 target_intent。"
        target = profile_for(target_intent)
        if resuming:
            ordinal = pending["ordinal"]
        else:
            if target.form == ctx.form:
                return SAME_FORM
            ordinal = handoff.reserve(ctx.settings.max_handoffs)
            if ordinal is None:
                return ALREADY

        inner = ctx.manager.get_agent(turn_context.runtime, turn_context.session, target)
        thread = f"{ctx.manager.thread_id(turn_context.session)}::handoff-{ordinal}"
        if resuming:
            for previous in pending.get("previous", []):
                interrupt(previous)
            response = interrupt(pending["payload"])
            resume_input = Command(resume={pending["interrupt_id"]: response})
        else:
            resume_input = None
        handoff_run = f"handoff:{getattr(runtime, 'tool_call_id', None) or ordinal}"
        runtime_config = getattr(runtime, "config", None) or {}
        outer_run = str(runtime_config.get("run_id") or "turn")
        writer = getattr(runtime, "stream_writer", None)

        def emit(
            node_kind: str,
            phase: str,
            *,
            run_id: str = "",
            parent_run_id: str = "",
            agent: str = "",
            name: str = "",
            content: str = "",
            status: str = "",
            data: Any = None,
        ) -> None:
            if not callable(writer):
                return
            writer(
                {
                    "kind": RUN_EVENT_KIND,
                    "node_kind": node_kind,
                    "phase": phase,
                    "run_id": run_id or handoff_run,
                    "parent_run_id": parent_run_id or outer_run,
                    "root_run_id": handoff_run,
                    "agent": agent,
                    "name": name,
                    "content": content,
                    "status": status,
                    "data": data,
                }
            )

        emit(
            "handoff",
            "start",
            run_id=handoff_run,
            parent_run_id=outer_run,
            name="handoffTask",
            status="running",
            data={
                "from": ctx.form,
                "to": target_intent,
                "reason": reason,
                "notes": notes,
                "thread": thread,
            },
        )
        config = RunnableConfig(
            configurable={
                "thread_id": thread,
                "session_id": get_configurable("session_id"),
                "project_id": get_configurable("project_id"),
                "redact_terms": get_redact_terms(),
                "log_outer_turn_calls": False,
                "git_approval_turn": get_configurable("git_approval_turn"),
            },
            recursion_limit=ctx.settings.agent_recursion_limit,
        )
        payload = resume_input if resume_input is not None else {
            "messages": [
                {
                    "role": "user",
                    "content": _inner_input(
                        turn_context.request.message, turn_context.request.dialogue,
                        form=ctx.form, reason=reason, notes=notes,
                    ),
                }
            ]
        }
        # 把环境 config 摘掉再跑内层：langchain 靠 ``var_child_runnable_config`` 这个
        # ContextVar 把回调管理器传给子 run，而 ``ensure_config`` 对 callbacks 只叠加、
        # 不改写（显式传 ``callbacks=[]`` 无效 —— 空列表被忽略）。不断开的话，内层模型
        # 的事件会带着**空 namespace** 混进外层 v3 流，被 ``V3Translator`` 当成外层
        # 自己的正文下发并落库。
        #
        # 但「不混进外层流」不等于「什么日志都没有」：这里自己消费内层的 v3 事件流，
        # 用一份**带 ``handoff `` 前缀**的 AgentRunLog 记摘要和流式产出，并把
        # 用量交回外层（``handoff.usage_sink``）；内层正文 / 思考 / 工具过程改走
        # ``runtime.stream_writer`` 的 run trace，内嵌在 handoff 卡片里。
        token = var_child_runnable_config.set({})
        started = time.monotonic()
        run_log = AgentRunLog(prefix="handoff ")
        logger.info(
            "[run=%s parent=%s] 能力交接开始：public_id=%s %s→%s 线程=%s",
            handoff_run,
            outer_run,
            turn_context.session.public_id,
            ctx.form,
            target_intent,
            thread,
        )
        paused = False
        result: Any = None
        trace = V3Translator(run_id=current_logical_run.get() or "")
        if pending:
            trace.restore(pending.get("todo_state") or {})
        model_runs: dict[tuple[str, ...], str] = {}
        trace_seq = 0
        try:
            streamer = getattr(inner, "astream_events", None)
            if streamer is None:
                # 单测 / 脚本里的假 agent 可能只有 ainvoke：退回旧路径，日志与账就不记。
                result = await inner.ainvoke(payload, config=config, context=turn_context)
            else:
                stream = await streamer(payload, config=config, context=turn_context, version="v3")
                names = ToolNames()
                async for event in stream:
                    method = method_of(event)
                    namespace = namespace_of(event)
                    if method == "messages":
                        trace_seq += 1
                        agent = str(metadata_of(event).get("lc_agent_name") or "")
                        run_id = (
                            run_id_of(event)
                            or model_runs.get(namespace)
                            or f"{handoff_run}:model:{trace_seq}"
                        )
                        parent = delegation_id(namespace) or handoff_run
                        if event_name(event) == "message-start":
                            model_runs[namespace] = run_id
                            emit(
                                "model",
                                "start",
                                run_id=run_id,
                                parent_run_id=parent,
                                agent=agent,
                                status="running",
                            )
                        run_log.set_run_context(run_id, parent)
                        run_log.on_message(event)
                        for part in trace.feed(event):
                            kind = part.get("type")
                            if kind == "todos":
                                emit(
                                    "todos",
                                    "delta",
                                    run_id=run_id,
                                    parent_run_id=parent,
                                    agent=agent,
                                    data={"items": part.get("items") or []},
                                )
                            elif kind in {"ai", "reasoning"}:
                                emit(
                                    "model",
                                    "delta",
                                    run_id=run_id,
                                    parent_run_id=parent,
                                    agent=str(part.get("agent") or agent),
                                    content=str(part.get("content") or ""),
                                    data={"part": "progress_text" if kind == "ai" else kind},
                                )
                        if event_name(event) == "message-finish":
                            emit(
                                "model",
                                "finish",
                                run_id=run_id,
                                parent_run_id=parent,
                                agent=agent,
                                status="done",
                            )
                    elif method == "custom" and (payload_of(event) or {}).get("kind") == TODO_EVENT_KIND:
                        for part in trace.feed(event):
                            emit("todos", "delta", run_id=handoff_run, parent_run_id=outer_run,
                                 data={"items": part.get("items") or []})
                    elif method == "tools":
                        kind = event_name(event)
                        call_id = call_id_of(event) or f"{handoff_run}:tool:{trace_seq}"
                        parent = model_runs.get(namespace) or delegation_id(namespace) or handoff_run
                        if kind == "tool-started":
                            called = names.remember(event)
                            emit(
                                "tool",
                                "start",
                                run_id=call_id,
                                parent_run_id=parent,
                                name=called or "",
                                status="running",
                                data={"input": (payload_of(event) or {}).get("input")},
                            )
                        elif kind == "tool-finished":
                            called = names.resolve(event)
                            emit(
                                "tool",
                                "finish",
                                run_id=call_id,
                                parent_run_id=parent,
                                name=called or "",
                                status="done",
                                content=str((payload_of(event) or {}).get("output", "")),
                            )
                interrupts = await stream.interrupts() if callable(getattr(stream, "interrupts", None)) else []
                if interrupts:
                    item = interrupts[0]
                    # Only the first interrupt reaches the outer graph. The other
                    # tools may stay paused across a worker restart without replay.
                    workspaces = {}
                    for pause in interrupts:
                        if isinstance(pause.value, dict) and (approval_id := pause.value.get("approval_id")):
                            checkpoint = turn_context.approval_checkpoint(approval_id)
                            if checkpoint is not None:
                                workspaces[approval_id] = checkpoint
                    handoff.approval = {
                        "workspaces": workspaces,
                        "tool_call_id": tool_call_id,
                        "ordinal": ordinal,
                        "intent": target_intent,
                        "payload": item.value,
                        "interrupt_id": item.id,
                        "todo_state": trace.checkpoint(terms=get_redact_terms()),
                        "previous": ([*pending.get("previous", []), pending["payload"]] if resume_input is not None else []),
                    }
                    # Restore the outer graph context before propagating its interrupt.
                    var_child_runnable_config.reset(token)
                    token = None
                    interrupt(item.value)
                handoff.approval = None
                snapshot = await inner.aget_state(config)
                result = snapshot.values
        except GraphInterrupt:
            paused = True
            raise
        except Exception as exc:
            emit(
                "handoff",
                "finish",
                run_id=handoff_run,
                parent_run_id=outer_run,
                name="handoffTask",
                status="error",
                content=f"{type(exc).__name__}: {exc}",
            )
            raise
        else:
            emit(
                "handoff",
                "finish",
                run_id=handoff_run,
                parent_run_id=outer_run,
                name="handoffTask",
                status="done",
            )
        finally:
            # The interrupted inner graph needs its workspace until the approval snapshot is saved.
            if ctx.form == QA_FORM and not paused:
                turn_context.restore_qa_view()
            if token is not None:
                var_child_runnable_config.reset(token)
            usage = run_log.usage_snapshot()
            if handoff.usage_sink is not None:
                handoff.usage_sink(usage)
        body = final_text(result)
        logger.info(
            "[run=%s parent=%s] 能力交接：public_id=%s %s→%s 线程=%s 用时=%.1fs 回正文 %d 字",
            handoff_run,
            outer_run,
            turn_context.session.public_id, ctx.form, target_intent, thread,
            time.monotonic() - started, len(body),
        )
        if not body:
            return EMPTY_RESULT
        limit = ctx.settings.handoff_result_max
        if len(body) > limit:
            body = f"{body[:limit]}\n\n（结果过长，已截断）"
        return f"已交给「{target_intent}」形态完成，它回给你的结果：\n\n{body}"

    return [handoffTask]
