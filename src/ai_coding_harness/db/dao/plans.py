"""方案对象与步骤状态的 DAO。"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import Plan

from ._common import _now
from .structured_plans import AWAITING_CONFIRMATION

_CURRENT_PLAN_STATUSES = ("pending", "failed", AWAITING_CONFIRMATION)


# ---------------------------------------------------------------------------
# plans
# ---------------------------------------------------------------------------
async def get_unexecuted_plan(db: AsyncSession, *, session_id: int) -> Plan | None:
    """取该会话下最新的一条未执行（pending）方案。"""
    return await db.scalar(
        select(Plan)
        .where(Plan.session_id == session_id, Plan.status == "pending")
        .order_by(Plan.created_at.desc())
        .limit(1)
    )


async def get_replaceable_plan(db: AsyncSession, *, session_id: int) -> Plan | None:
    """取当前可由新方案替代的那一份（最新 pending / failed）。

    一个会话的当前进度最多保留一份方案；``done`` 是已完成任务的历史，``executing``
    正在执行，三者都不自动替代。
    """
    return await db.scalar(
        select(Plan)
        .where(
            Plan.session_id == session_id,
            Plan.status.in_(_CURRENT_PLAN_STATUSES),
        )
        .order_by(Plan.id.desc())
        .limit(1)
        .with_for_update()
    )


async def get_latest_plan(db: AsyncSession, *, session_id: int) -> Plan | None:
    """取该会话最新的一条当前方案（给「展示当前进度」用）。

    ``get_unexecuted_plan`` 只认 pending，方案一开工就取不到了；面板要的是正在
    推进或刚完成的那一份。按 id 倒序，避免同秒创建的两份方案靠 created_at 分不出先后。
    用户软删（``closed``）和已被新方案替代（``superseded``）的方案不参与：
    它们不再是当前进度，但行仍留在库里供 PR / 方案 ID 追溯。
    """
    return await db.scalar(
        select(Plan)
        .where(
            Plan.session_id == session_id,
            Plan.status.not_in(("draft", "closed", "superseded")),
        )
        .order_by(Plan.id.desc())
        .limit(1)
    )


async def get_plan(
    db: AsyncSession, *, session_id: int, plan_id: int, for_update: bool = False,
) -> Plan | None:
    """按 id 取本会话的一条方案。**含 closed / superseded** —— 归档只是状态变了。

    ``WHERE`` 里限定 ``session_id``：模型给的 plan_id 可能来自别的会话（或纯属猜的），
    跨会话读写方案是不该发生的事。
    """
    stmt = select(Plan).where(Plan.id == plan_id, Plan.session_id == session_id)
    return await db.scalar(stmt.with_for_update() if for_update else stmt)


async def plan_status(
    db: AsyncSession, *, session_id: int, plan_id: int
) -> str | None:
    """只要**状态那一列**（方案不存在返回 ``None``）。

    判「这份方案还能不能拿去实施」不该把方案正文拖回来 —— 正文是大对象（实测一份一万字），
    而调用方要的只是一个布尔。少 SELECT 一列就少传一万字，这一条是给主控在派 coder 之前
    反复判定用的（见 ``tools/plan.py`` 的 ``planExists``）。
    """
    return await db.scalar(
        select(Plan.status).where(Plan.id == plan_id, Plan.session_id == session_id)
    )


async def get_plan_reference(
    db: AsyncSession, *, session_id: int, plan_id: int | None = None,
) -> dict[str, int | str] | None:
    """主控用于调度的方案引用，不查询正文或步骤。"""
    query = select(Plan.id, Plan.title, Plan.status, Plan.parallel_execution).where(
        Plan.session_id == session_id
    )
    if plan_id is None:
        query = query.where(Plan.status.not_in(("draft", "closed", "superseded")))
    else:
        query = query.where(Plan.id == plan_id)
    row = (await db.execute(query.order_by(Plan.id.desc()).limit(1))).first()
    if row is None:
        return None
    result = {"plan_id": row.id, "title": (row.title or "实施方案")[:120], "status": row.status}
    if row.parallel_execution:
        result["parallel_execution"] = True
    return result


async def set_plan_status(
    db: AsyncSession, plan_id: int, status: str, *, session_id: int | None = None
) -> bool:
    """改方案状态。给了 ``session_id`` 就顺带限定会话（新工具都会给）。

    ``closed`` 是用户软删除，``superseded`` 是被新方案替代；两者都留在库里，
    但面板与「未执行方案」都不再认它们。
    """
    values: dict = {"status": status, "updated_at": _now()}
    if status == "executing":
        values["started_at"] = _now()
    elif status in ("done", "failed"):
        values["finished_at"] = _now()
    stmt = update(Plan).where(Plan.id == plan_id)
    if session_id is not None:
        stmt = stmt.where(Plan.session_id == session_id)
    result = await db.execute(stmt.values(**values))
    return bool(result.rowcount)
