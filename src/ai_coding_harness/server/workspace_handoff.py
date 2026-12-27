"""Transfer a sealed workspace and its unfinished work inside the archive transaction."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.config import Settings
from ai_coding_harness.db.dao.session_repositories import list_bindings
from ai_coding_harness.db.models import (
    AgentSession,
    Plan,
    PlanCheckout,
    PlanRepository,
    PlanStep,
    SessionArchive,
    WorkTaskRepository,
)
from ai_coding_harness.sandbox.volumes import build_workspace_volume
from ai_coding_harness.server.session_archive import ArchiveConflict
from ai_coding_harness.server.session_branch import create_context_branch


def validate_handoff(settings: Settings, source: AgentSession) -> None:
    if source.workspace_status == "provisioning":
        raise ArchiveConflict("工作区仍在创建，请稍后再试。")
    try:
        volume = build_workspace_volume(settings, str(source.workspace_id)) if settings.sandbox_volume_enabled else None
    except ValueError as exc:
        raise ArchiveConflict("工作区持久卷配置无效，无法续接。") from exc
    if volume is None or (volume.pvc and settings.sandbox_volume_delete_on_termination):
        raise ArchiveConflict("续接需要持久工作区，且销毁沙箱时必须保留工作区卷。")


async def transfer_workspace(
    db: AsyncSession, source: AgentSession, entry: SessionArchive, rows: list[dict], tasks: list[WorkTaskRepository],
) -> AgentSession:
    if source.status != "archived" or entry.session_id != source.id or entry.successor_session_id or not tasks:
        raise ArchiveConflict("归档状态已变化，无法续接。")
    old = {b.id: b for b in await list_bindings(db, source.id)}
    if not old:
        raise ArchiveConflict("原会话缺少仓库绑定。")
    child = await create_context_branch(db, source, rows, None)
    child.workspace_id = source.workspace_id
    child.title = source.title
    entry.successor_session_id = child.id
    new = {b.repository_id: b.id for b in await list_bindings(db, child.id)}

    def remap(key: int | None) -> int:
        if key not in old or old[key].repository_id not in new:
            raise ArchiveConflict("原仓库绑定缺失或已变化，无法安全移交工作区。")
        return new[old[key].repository_id]

    plan_ids = {task.plan_id for task in tasks if task.plan_id is not None}
    if plan_ids:
        plans = list(await db.scalars(select(Plan).where(
            Plan.id.in_(plan_ids), Plan.session_id == source.id,
        ).with_for_update()))
        if {plan.id for plan in plans} != plan_ids:
            raise ArchiveConflict("方案不属于原会话，无法续接。")
        for plan in plans:
            plan.session_id = child.id
        for model in (PlanRepository, PlanStep, PlanCheckout):
            for row in await db.scalars(select(model).where(model.plan_id.in_(plan_ids)).with_for_update()):
                row.session_repo_id = remap(row.session_repo_id)

    # Keep delivered stages with their plan so PR verification remains valid.
    task_ids = {task.id for task in tasks}
    related = await db.scalars(select(WorkTaskRepository).where(
        WorkTaskRepository.id.in_(task_ids) | (WorkTaskRepository.plan_id.in_(plan_ids) & (WorkTaskRepository.session_id == source.id)),
    ).with_for_update())
    moved = []
    for task in related:
        target = remap(task.session_repo_id)
        binding = old[task.session_repo_id]
        if (task.user_id != source.user_id or task.session_id != source.id
                or (task.git_platform, task.owner.lower(), task.repo.lower())
                != (binding.platform, binding.owner, binding.name)):
            raise ArchiveConflict(f"任务 #{task.id} 的会话或仓库不匹配。")
        moved.append(task)
        task.session_repo_id = target
    for task in moved:
        task.session_id = child.id
    await db.flush()
    return child
