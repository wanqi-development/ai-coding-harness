"""Storage and lifecycle for structured plans."""

from __future__ import annotations

from collections.abc import Sequence
from graphlib import CycleError, TopologicalSorter
from uuid import uuid4

from sqlalchemy import case, func, select, update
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
    """Serialize mutations for this plan."""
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


async def missing_step_details(db: AsyncSession, plan_id: int) -> list[str]:
    rows = await db.execute(
        select(PlanStep.step_id)
        .where(
            PlanStep.plan_id == plan_id,
            (func.coalesce(PlanStep.content_md, "") == "") | (PlanStep.done_criteria == []),
        )
        .order_by(PlanStep.position)
    )
    return list(rows.scalars())


def failure_scope() -> str:
    from ai_coding_harness.agent.turn_context import current_turn
    from ai_coding_harness.server.output_run_context import current_logical_run

    turn = current_turn()
    return current_logical_run.get() or (turn.retry_scope if turn else "")


async def step_index(db: AsyncSession, plan_id: int) -> list[dict]:
    run = failure_scope()
    rows = await db.execute(
        select(
            PlanStep.step_id, PlanStep.goal, PlanStep.depends_on, PlanStep.write_scope,
            PlanStep.status, PlanStep.session_repo_id, PlanStep.read_scope,
            case(
                (PlanStep.evidence["failure_run"].astext == run, PlanStep.evidence["failures"].as_integer()),
                else_=0,
            ).label("attempt_count"),
            (PlanStep.evidence["requires_replan"].astext == "true").label("requires_replan"),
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
    return {
        step_id: {key: value for key, value in (evidence or {}).items()
                  if key in ("checks", "artifacts", "summary", "integration", "commit_sha")}
        for step_id, evidence in rows
    }


async def progress(db: AsyncSession, plan_id: int) -> dict[str, int]:
    counts = dict((await db.execute(
        select(PlanStep.status, func.count()).where(PlanStep.plan_id == plan_id).group_by(PlanStep.status)
    )).all())
    return {"total": sum(counts.values()), **{k: counts.get(k, 0) for k in ("pending", "running", "done", "failed")}}


def reset_failed_step(step: PlanStep, *, reset_at: str) -> None:
    """Open a fresh attempt while retaining evidence from the previous attempts."""
    evidence = dict(step.evidence or {})
    history = [item for item in (evidence.pop("reset_history", None) or []) if isinstance(item, dict)]
    history.append({"reset_at": reset_at, "evidence": evidence})
    step.execution_token = None
    step.status = "pending"
    step.evidence = {
        "reset_history": history,
        **{key: evidence[key] for key in ("failure_run", "failures") if key in evidence},
    }


def start_attempt(plan: Plan, step: PlanStep, *, task_id: int | None, run_id: str | None) -> int:
    """Caller owns the plan lock and has checked eligibility against the current graph."""
    if plan.status in {"pending", "failed"}:
        now = _now()
        if plan.status == "failed":
            plan.parallel_validation = None
        plan.status, plan.started_at, plan.finished_at = "executing", now, None
        if step.status == "failed":
            reset_failed_step(step, reset_at=now.isoformat())
    evidence = dict(step.evidence or {})
    previous = evidence.get("attempts")
    attempts = list(previous) if isinstance(previous, list) else []
    number = len(attempts) + 1
    attempts.append({"attempt": number, "status": "running"})
    if task_id is not None:
        evidence["claim"] = {"task_id": task_id, "run_id": run_id}
    step.evidence = {**evidence, "attempts": attempts}
    step.execution_token = uuid4().hex
    step.status = "running"
    return number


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
        *([plan.summary] if plan.summary else []),
        plan.content,
        *(["允许按依赖与写入范围并行执行。"] if plan.parallel_execution else []),
        *([f"并行上限：{plan.max_parallelism}"] if plan.max_parallelism else []),
        "\n".join([f"{fence}mermaid", *diagram, fence]),
    ]
    for step in steps:
        criteria = "\n".join(f"- {item}" for item in step.done_criteria)
        status = {"running": "执行中", "done": "已完成", "failed": "失败", "pending": "待执行"}.get(step.status, step.status)
        details = [f"状态：{status}"]
        if step.session_repo_id:
            details.append(f"仓库 #{step.session_repo_id}")
        if step.read_scope:
            details.append("读取范围：" + "、".join(step.read_scope))
        if step.write_scope:
            details.append("修改范围：" + "、".join(step.write_scope))
        sections.append(
            f"### {step.step_id} {step.goal}\n\n{' · '.join(details)}\n\n{step.content_md or ''}"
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
