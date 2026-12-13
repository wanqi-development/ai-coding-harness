"""Storage and lifecycle for structured plans."""

from __future__ import annotations

from collections.abc import Sequence
from graphlib import CycleError, TopologicalSorter

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ai_coding_harness.db.dao._common import _now
from ai_coding_harness.db.models import Plan, PlanStep

STRUCTURED_FORMAT = 2
AWAITING_CONFIRMATION = "awaiting_confirmation"


def scope_paths(paths: list[str]) -> tuple[str, ...]:
    clean = tuple(path.rstrip("/") for path in paths)
    if any(
        not path or "\\" in path or any(char in path for char in "*?[]:\0\r\n")
        or any(part in {"", ".", "..", ".git"} for part in path.split("/"))
        for path in clean
    ):
        return ()
    return clean


def validate_dependencies(graph: dict[str, list[str]]) -> None:
    if not graph:
        raise ValueError("方案至少需要一个步骤")
    for step_id, dependencies in graph.items():
        missing = sorted(set(dependencies) - graph.keys())
        if missing:
            raise ValueError(f"{step_id} 引用了不存在的步骤：{', '.join(missing)}")
        if step_id in dependencies:
            raise ValueError(f"{step_id} 不能依赖自身")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError("步骤依赖成环：" + " → ".join(exc.args[1])) from exc


async def lock_structured_plan(
    db: AsyncSession, *, session_id: int, plan_id: int, statuses: Sequence[str],
    touch: bool = True,
) -> bool:
    """Serialize mutations for this plan on both SQLite and PostgreSQL."""
    result = await db.execute(
        update(Plan)
        .where(
            Plan.id == plan_id,
            Plan.session_id == session_id,
            Plan.format_version == STRUCTURED_FORMAT,
            Plan.status.in_(statuses),
        )
        .values(updated_at=_now() if touch else Plan.updated_at)
    )
    return bool(result.rowcount)


async def list_plan_steps(
    db: AsyncSession, plan_id: int, step_ids: Sequence[str] | None = None
) -> list[PlanStep]:
    query = select(PlanStep).where(PlanStep.plan_id == plan_id).order_by(PlanStep.position)
    if step_ids is not None:
        query = query.where(PlanStep.step_id.in_(step_ids))
    return list(await db.scalars(query))


async def missing_step_bodies(db: AsyncSession, plan_id: int) -> list[str]:
    return list(await db.scalars(
        select(PlanStep.step_id)
        .where(PlanStep.plan_id == plan_id, PlanStep.content_md.is_(None))
        .order_by(PlanStep.position)
    ))


async def step_index(db: AsyncSession, plan_id: int) -> list[dict]:
    rows = await db.execute(
        select(
            PlanStep.step_id, PlanStep.goal, PlanStep.depends_on, PlanStep.write_scope,
            PlanStep.status, PlanStep.session_repo_id
        )
        .where(PlanStep.plan_id == plan_id)
        .order_by(PlanStep.position)
    )
    return [dict(row) for row in rows.mappings()]


async def upstream_results(
    db: AsyncSession, plan_id: int, dependencies: list[str]
) -> dict[str, dict]:
    if not dependencies:
        return {}
    rows = await db.execute(
        select(PlanStep.step_id, PlanStep.evidence)
        .where(
            PlanStep.plan_id == plan_id,
            PlanStep.step_id.in_(dependencies),
            PlanStep.status == "done",
        )
    )
    return {step_id: evidence or {} for step_id, evidence in rows}


async def confirm_plan(
    db: AsyncSession, *, session_id: int, plan_id: int
) -> bool:
    result = await db.execute(
        update(Plan)
        .where(
            Plan.id == plan_id,
            Plan.session_id == session_id,
            Plan.format_version == STRUCTURED_FORMAT,
            Plan.status == AWAITING_CONFIRMATION,
        )
        .values(status="pending", updated_at=_now())
    )
    return bool(result.rowcount)


def reset_failed_step(step: PlanStep, *, reset_at: str) -> None:
    """Open a fresh attempt while retaining evidence from the previous attempts."""
    evidence = dict(step.evidence or {})
    history = [item for item in (evidence.pop("reset_history", None) or []) if isinstance(item, dict)]
    history.append({"reset_at": reset_at, "evidence": evidence})
    step.status = "pending"
    step.evidence = {"reset_history": history}


async def reset_failed_plan(
    db: AsyncSession, *, session_id: int, plan_id: int, confirmed: bool,
) -> dict:
    """Reset failed steps and keep completed evidence in the current transaction."""
    if not await lock_structured_plan(
        db, session_id=session_id, plan_id=plan_id, statuses=("failed",),
    ):
        raise ValueError("只能重置本会话中状态为 failed 的结构化方案。")
    plan = await db.get(Plan, plan_id)
    assert plan is not None
    steps = await list_plan_steps(db, plan_id)
    running = [step.step_id for step in steps if step.status == "running"]
    if running:
        raise ValueError(f"方案仍有 running 步骤，不能重置：{', '.join(running)}。")

    reset_at = _now().isoformat()
    reset_steps = []
    for step in steps:
        if step.status != "failed":
            continue
        reset_failed_step(step, reset_at=reset_at)
        reset_steps.append(step.step_id)

    plan.status = "pending" if confirmed else AWAITING_CONFIRMATION
    plan.started_at = None
    plan.finished_at = None
    plan.parallel_validation = None
    return {
        "plan_id": plan_id,
        "status": plan.status,
        "reset_steps": reset_steps,
        "preserved_done_steps": [step.step_id for step in steps if step.status == "done"],
        "next_action": (
            ("retry_failed_steps" if reset_steps else "rerun_final_validation")
            if confirmed else "confirm_implementation"
        ),
        "requires_confirmation": not confirmed,
    }


def plan_document(plan: Plan, steps: Sequence[PlanStep]) -> str:
    """Render the human-readable document from the same edges used for execution."""
    ids = {step.step_id: f"node{step.position}" for step in steps}
    diagram = ["flowchart LR"]
    for step in steps:
        label = " ".join(f"{step.step_id} {step.goal}".split())
        for char, code in (("#", 35), ('"', 34), ("<", 60), (">", 62), ("`", 96), ("&", 38)):
            label = label.replace(char, f"#{code};")
        diagram.append(f'    {ids[step.step_id]}["{label}"]')
        for upstream in step.depends_on:
            diagram.append(f"    {ids[upstream]} --> {ids[step.step_id]}")

    fence = "`" * 3
    sections = [
        f"# {plan.title or '实施方案'} (#{plan.id})",
        plan.content,
        *(["允许按依赖与写入范围并行执行。"] if plan.parallel_execution else []),
        "\n".join([f"{fence}mermaid", *diagram, fence]),
    ]
    for step in steps:
        criteria = "\n".join(f"- {item}" for item in step.done_criteria)
        sections.append(
            f"### {step.step_id} {step.goal}\n\n{step.content_md or ''}"
            f"\n\n**验收标准**\n\n{criteria}"
        )
        if step.evidence:
            proof = [
                f"- {item['criterion']}. {item['observation']}"
                for item in step.evidence.get("checks", [])
            ]
            proof.extend(f"- 产物：{artifact}" for artifact in step.evidence.get("artifacts", []))
            if reason := step.evidence.get("failure_reason"):
                proof.append(f"- 失败原因：{reason}")
            if proof:
                sections.append("**验收记录**\n\n" + "\n".join(proof))
    if plan.parallel_validation:
        validation = plan.parallel_validation
        details = [item["observation"] for item in validation.get("checks", [])]
        if reason := validation.get("failure_reason"):
            details.append(f"失败原因：{reason}")
        sections.append("### 整体验证\n\n" + "\n".join(f"- {item}" for item in details))
    return "\n\n".join(sections)
