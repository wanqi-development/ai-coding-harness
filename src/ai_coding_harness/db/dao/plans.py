"""方案对象与步骤状态的 DAO。"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.models import Plan

from ._common import _now


# ---------------------------------------------------------------------------
# plans
# ---------------------------------------------------------------------------
async def get_latest_plan(db: AsyncSession, *, session_id: int, include_drafts: bool = False) -> Plan | None:
    """取该会话最新的一条当前方案（给「展示当前进度」用）。

    按 id 倒序，避免同秒创建的两份方案靠 created_at 分不出先后。
    用户软删（``closed``）和已被新方案替代（``superseded``）的方案不参与：
    它们不再是当前进度，但行仍留在库里供 PR / 方案 ID 追溯。
    """
    excluded = ("closed", "superseded") if include_drafts else ("draft", "closed", "superseded")
    return await db.scalar(
        select(Plan)
        .where(
            Plan.session_id == session_id,
            Plan.status.not_in(excluded),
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
    """读取本会话方案的状态。"""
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
    stmt = update(Plan).where(Plan.id == plan_id, Plan.status != "closed")
    if session_id is not None:
        stmt = stmt.where(Plan.session_id == session_id)
    result = await db.execute(stmt.values(**values))
    return bool(result.rowcount)
