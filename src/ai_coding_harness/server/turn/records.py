"""Server 轮次编排：records。"""

import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from ai_coding_harness.db import Database, dao
from ai_coding_harness.db.dao import structured_plans as structured
from ai_coding_harness.db.models import Plan, SessionRecord, SessionRecordDetail, TurnInterrupt
from ai_coding_harness.safety.redact import (
    redact,
)
from ai_coding_harness.server.output_run_context import current_execution_id, current_logical_run
from ai_coding_harness.server.repo_memory_sync import (
    PrMemorySummary,
)
from ai_coding_harness.session.manager import (
    Session,
)

logger = logging.getLogger(__name__)

from .common import (
    CANCELLED_BY_USER,
    INTERRUPTED_EMPTY,
    INTERRUPTED_PARTIAL,
    _redacted_parts,
    _title_from,
    load_plan_payload,
)

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_CONFIRM_PLAN = re.compile(
    r"(?:确认实施|开始实施|按方案实施|按方案执行|(?P<resume>继续实施|续跑方案))"
    r"(?:[ \t]*#(?P<plan_id>[1-9][0-9]{0,17}))?"
    r"(?:[,，][ \t]*重试步骤[ \t]+[A-Za-z][A-Za-z0-9_-]{0,31})?[。！!]?"
)


def _parse_pr_summaries(text: str) -> dict[int, PrMemorySummary]:
    """解析模型给出的一次性 PR 摘要；坏条目跳过，调用方再按标题兜底。"""
    raw = _FENCE.sub("", text.strip())
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    items = value.get("items") if isinstance(value, dict) else value
    if not isinstance(items, list):
        return {}
    out: dict[int, PrMemorySummary] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            continue
        kind = str(item.get("kind") or "修改").strip()
        if kind not in {"新增", "修改", "删除", "修复"}:
            kind = "修改"
        summary = str(item.get("summary") or "").strip()[:120]
        if number > 0 and summary:
            out[number] = PrMemorySummary(kind, summary)
    return out


class TurnRecords:
    """Business records and plan lookup for a session."""

    def __init__(self, *, database: Database) -> None:
        self._db = database

    async def record(
        self,
        session: Session,
        *,
        type: str,
        summary: str | None = None,
        ref_id: int | None = None,
        content: str | None = None,
        extra: dict | list | None = None,
    ) -> int | None:
        run_id = current_logical_run.get() or current_execution_id.get()
        if type == "assistant" and run_id:
            return await self.save_output_snapshot(
                session,
                run_id,
                content or "",
                extra if isinstance(extra, dict) else {},
                status="final",
            )
        try:
            async with self._db.session() as db:
                row = await dao.add_record(
                    db,
                    session_id=session.db_id,
                    type=type,
                    summary=summary,
                    ref_id=ref_id,
                    content=content,
                    extra=extra,
                )
                return row.id
        except Exception:
            logger.exception("写会话记录失败（不影响主流程）")
            return None

    async def save_output_snapshot(
        self,
        session: Session,
        run_id: str,
        content: str,
        extra: dict,
        *,
        status: str,
    ) -> int | None:
        try:
            async with self._db.session() as db:
                await db.execute(
                    insert(SessionRecord)
                    .values(
                        session_id=session.db_id,
                        run_id=run_id,
                        type="assistant",
                    )
                    .on_conflict_do_nothing(index_elements=["session_id", "run_id"])
                )
                row = await db.scalar(
                    select(SessionRecord)
                    .where(
                        SessionRecord.session_id == session.db_id,
                        SessionRecord.run_id == run_id,
                    )
                    .with_for_update()
                )
                assert row is not None
                detail = await db.get(SessionRecordDetail, row.id)
                if detail is None:
                    detail = SessionRecordDetail(record_id=row.id)
                    db.add(detail)
                previous = detail.extra if isinstance(detail.extra, dict) else {}
                execution_id = current_execution_id.get()
                previous_execution = previous.get("execution_id")
                if (
                    status == "partial"
                    and previous.get("output_snapshot_status") in ("final", "paused")
                    and (execution_id is None or execution_id == previous_execution)
                ):
                    return row.id
                row.summary = content[:200]
                detail.content = content
                detail.extra = {
                    **extra, "run_id": run_id, "execution_id": execution_id,
                    "output_snapshot_status": status,
                }
                return row.id
        except Exception:
            logger.exception("写入本轮累计快照失败：run_id=%s", run_id)
            return None

    async def is_output_interrupted(self, session: Session, execution_id: str) -> bool:
        async with self._db.session() as db:
            # Later executions can replace the assistant snapshot. A durable
            # checkpoint still proves that the earlier execution reached a pause.
            paused = await db.scalar(
                select(TurnInterrupt.id).where(
                    TurnInterrupt.session_id == session.db_id,
                    TurnInterrupt.execution_id == execution_id,
                    TurnInterrupt.graph_interrupt_id.is_not(None),
                ).limit(1)
            )
            if paused is not None:
                return True
            return (
                await db.scalar(
                    select(SessionRecord.id)
                    .join(SessionRecordDetail, SessionRecordDetail.record_id == SessionRecord.id)
                    .where(
                        SessionRecord.session_id == session.db_id,
                        func.coalesce(
                            SessionRecordDetail.extra["execution_id"].as_string(),
                            SessionRecordDetail.extra["run_id"].as_string(),
                        ) == execution_id,
                        (
                            (
                                SessionRecordDetail.extra["reason"].as_string()
                                == "output_unavailable"
                            )
                            | (
                                SessionRecordDetail.extra["output_snapshot_status"].as_string()
                                .in_(("final", "paused"))
                            )
                        ),
                    )
                    .limit(1)
                )
                is not None
            )

    async def record_plan_once(self, session: Session, plan: dict[str, Any]) -> None:
        """把「方案已生成」写进聊天流（``type='plan'``），**同一份方案只写一条**。

        方案发布后会多次更新步骤进度和整体状态；每次改都追加一条记录，
        聊天流就会变成「方案已更新」的流水。所以按 ``plan_id`` 去重，判据放在库里
        （``dao.plan_record_exists``）—— 一次新的运行里内存标记从零起步，只靠内存会重复写。

        记录里存**方案全文**：前端那条链接点开就地展开，不必再补一次请求；刷新页面走
        ``/records`` 拿到的也是同一份内容。
        """
        plan_id = int(plan["plan_id"])
        try:
            async with self._db.session() as db:
                if await dao.plan_record_exists(db, session_id=session.db_id, plan_id=plan_id):
                    return
        except Exception:
            logger.exception("查方案记录失败（不影响主流程）")
            return
        await self.record(
            session,
            type="plan",
            summary=plan.get("title") or "实施计划",
            ref_id=plan_id,
            content=plan.get("content"),
            extra={
                "plan_id": plan_id,
                "status": plan.get("status"),
                "steps": plan.get("steps") or [],
                **({"format_version": plan["format_version"]} if "format_version" in plan else {}),
            },
        )

    async def record_interrupted(
        self,
        session: Session,
        text: str,
        parts: list[dict],
        intent: str,
        terms: tuple[str, ...],
        exc: BaseException | None = None,
        *,
        progress: list[str] | None = None,
        closing: str | None = None,
        extra: Mapping[str, Any] | None = None,
        usage: dict[str, Any] | None = None,
        changes: Mapping[str, Any] | None = None,
        elapsed_ms: int | None = None,
    ) -> None:
        """一轮跑到一半断了：把已产出的部分补一条记录，别让它在历史里凭空消失。

        正文与异常文本都过脱敏（异常文本常把工具返回值整段带上），原文只进日志。
        标记与错误都写进正文，前端收到 error 帧时也是把错误文本追加在正文后面
        （``App.vue``），这样刷新后按记录回放看到的东西跟实时那次一样。

        没有正文时也记 —— 否则时间线上就是一条用户消息后面空着，看不出这轮出过事。
        「未产出内容」的判据是**用户看到过东西没有**：正文或待办树都算，只有待办时
        标记得说部分输出，说「未产出内容」会和上面那个待办框自相矛盾。

        ``exc=None`` 走的是**非故障**那条路（取消，或循环守卫中止本轮）：措辞与错误分开
        写，「错误：CancelledError」对用户毫无意义；有没有产出也不分两句 —— 中止就是中止。
        这条路默认的措辞是用户终止，另外两种情形用 ``closing`` 换措辞、``extra`` 换
        ``extra`` 里的分流标记（见 ``middleware/guard.py`` 的 ``TurnStop``）。
        """
        has_todos = any(part["kind"] == "todos" for part in parts)
        if exc is None:
            head = note = closing or CANCELLED_BY_USER
            marker: dict[str, Any] = dict(extra) if extra else {"cancelled": True}
        else:
            safe_error = redact(str(exc), terms)
            head = INTERRUPTED_PARTIAL if (text or has_todos or progress) else INTERRUPTED_EMPTY
            note = f"{head}\n错误：{safe_error}"
            marker = {
                "error": {"type": type(exc).__name__, "message": safe_error},
            }
        # 每条都是「这一条不是完整的回答」，故 partial 都在；靠 cancelled / aborted / error 再分家
        fields: dict[str, Any] = {"intent": intent, "partial": True, **marker}
        if usage is not None:
            # 中断的轮次同样入账（钱真花了），``usage.interrupted`` 已标成真
            fields["usage"] = usage
        if elapsed_ms is not None:
            fields["elapsed_ms"] = max(0, int(elapsed_ms))
        if changes is not None:
            # 中止前已经建成的 PR 仍要展示改动（2026-10-20：reviewer 触发循环守卫后
            # 整块「本轮改动」消失，用户以为功能没了）
            fields["changes"] = changes
        if has_todos or progress:
            # 有 parts 时前端按 parts 回放、content 整段被忽略，标记得补进块序列尾部
            fields["parts"] = [
                *_redacted_parts(
                    [
                        *({"kind": "progress_text", "content": part} for part in (progress or [])),
                        *(part for part in parts if not progress or part["kind"] == "todos"),
                    ],
                    terms,
                ),
                {"kind": "text", "content": note},
            ]
        await self.record(
            session,
            type="assistant",
            summary=text[:200] or head,
            content=f"{text}\n\n{note}" if text else note,
            extra=fields,
        )

    async def name_session(self, session: Session, message: str) -> None:
        """用首条用户消息命名会话（已有标题的会话不受影响）。"""
        try:
            async with self._db.session() as db:
                await dao.set_session_title_if_empty(db, session.db_id, _title_from(message))
        except Exception:
            logger.exception("写会话标题失败（不影响主流程）")

    async def plan_snapshot(self, session: Session) -> dict[str, Any] | None:
        """读该会话最新方案并序列化；无方案或读库失败返回 None（不打断对话）。"""
        try:
            async with self._db.session() as db:
                plan = await dao.get_latest_plan(db, session_id=session.db_id)
                return None if plan is None else await load_plan_payload(db, plan)
        except Exception:
            logger.exception("读方案失败（不影响主流程）")
            return None

    async def confirm_requested_plan(self, session: Session, message: str) -> int | None:
        """Only an explicit user message can authorize a published structured plan."""
        match = _CONFIRM_PLAN.fullmatch(message.strip())
        if match is None:
            return None
        requested = int(match["plan_id"]) if match["plan_id"] else None
        return await self.confirm_plan_target(session, requested, resume=bool(match["resume"]))

    async def confirm_plan_target(
        self,
        session: Session,
        requested: int | None,
        *,
        resume: bool = False,
    ) -> int | None:
        """Validate a structured selection against this session and its plan state."""
        async with self._db.session() as db:
            if requested is None:
                candidates = (
                    await db.scalars(
                        select(Plan)
                        .where(
                            Plan.session_id == session.db_id,
                            Plan.status.in_(
                                ("pending", "executing", "failed", structured.AWAITING_CONFIRMATION)
                            ),
                        )
                        .order_by(Plan.id.desc())
                        .limit(2)
                    )
                ).all()
                if len(candidates) > 1:
                    ids = "、".join(f"#{candidate.id}" for candidate in candidates)
                    command = "续跑方案" if resume else "确认实施"
                    raise ValueError(
                        f"本会话有多个未结束的方案（例如 {ids}），请回复「{command} #方案编号」。"
                    )
                plan = candidates[0] if candidates else None
            else:
                plan = await dao.get_plan(db, session_id=session.db_id, plan_id=requested)
            if plan is None:
                if requested is not None:
                    raise ValueError(f"没有找到本会话的方案 #{requested}。")
                return None
            # This is a new user turn admitted by the session run lock. Approval resumes
            # use a separate entry point. Keep running steps so the coder can verify and
            # finish the existing attempt without discarding its work or evidence.
            if plan.status == "executing":
                return plan.id
            if resume and plan.status == structured.AWAITING_CONFIRMATION:
                raise ValueError(f"方案 #{plan.id} 正在等待确认，请回复「确认实施 #{plan.id}」。")
            if getattr(plan, "format_version", 1) != structured.STRUCTURED_FORMAT:
                if requested is None:
                    return None
                if plan.status == "pending":
                    return plan.id
                raise ValueError(f"方案 #{plan.id} 当前不可实施，状态为 {plan.status}。")
            if plan.status == "failed":
                if resume:
                    raise ValueError(
                        f"方案 #{plan.id} 已失败，请先用 create_plan 修正，或明确确认重试。"
                    )
                if not await structured.lock_structured_plan(
                    db,
                    session_id=session.db_id,
                    plan_id=plan.id,
                    statuses=("failed",),
                ):
                    raise ValueError(f"方案 #{plan.id} 状态已变化，请重新核对。")
                now = datetime.now(UTC).isoformat()
                for step in await structured.list_plan_steps(db, plan.id):
                    if step.status == "failed":
                        structured.reset_failed_step(step, reset_at=now)
                plan.status = "pending"
                plan.started_at = plan.finished_at = plan.parallel_validation = None
                return plan.id
            if plan.status == "pending":
                return plan.id
            if await structured.confirm_plan(db, session_id=session.db_id, plan_id=plan.id):
                return plan.id
            raise ValueError(f"方案 #{plan.id} 当前不可确认或续跑，状态为 {plan.status}。")
