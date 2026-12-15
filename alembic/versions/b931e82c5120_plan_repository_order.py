"""Persist plan repository bindings and their delivery order."""

from graphlib import CycleError, TopologicalSorter
from itertools import groupby

import sqlalchemy as sa
from alembic import op

revision = "b931e82c5120"
down_revision = "a4db876fc20e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = op.create_table(
        "plan_repositories",
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("plans.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("session_repo_id", sa.BigInteger(), sa.ForeignKey("session_repositories.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.UniqueConstraint("plan_id", "position"),
    )
    op.create_index("ix_plan_repositories_session_repo_id", "plan_repositories", ["session_repo_id"])
    op.execute("""
        UPDATE plan_steps AS step
        SET session_repo_id = binding.id
        FROM plans AS plan JOIN session_repositories AS binding
          ON binding.session_id = plan.session_id AND binding.is_primary
        WHERE step.plan_id = plan.id AND step.session_repo_id IS NULL
    """)
    rows = op.get_bind().execute(sa.text("""
        SELECT step.plan_id, step.step_id, step.session_repo_id, step.depends_on,
               binding.session_id = plan.session_id AS same_session
        FROM plan_steps AS step JOIN plans AS plan ON plan.id = step.plan_id
        LEFT JOIN session_repositories AS binding ON binding.id = step.session_repo_id
        ORDER BY step.plan_id, step.position
    """).columns(depends_on=sa.JSON())).mappings()
    inserts = []
    for plan_id, group in groupby(rows, key=lambda row: row["plan_id"]):
        steps = list(group)
        targets = {step["step_id"]: step["session_repo_id"] for step in steps}
        if not any(targets.values()):
            continue
        graph = {}
        for step in steps:
            target = targets[step["step_id"]]
            if not target or not step["same_session"]:
                raise RuntimeError(f"Plan {plan_id} step {step['step_id']} has no valid session repository")
            edges = graph.setdefault(target, {})
            for upstream in step["depends_on"] or []:
                if upstream not in targets:
                    raise RuntimeError(f"Plan {plan_id} refers to missing step {upstream}")
                if targets[upstream] != target:
                    edges[targets[upstream]] = None
        try:
            order = tuple(TopologicalSorter(graph).static_order())
        except CycleError as exc:
            raise RuntimeError(f"Plan {plan_id} has cyclic repository delivery dependencies") from exc
        inserts.extend(dict(plan_id=plan_id, session_repo_id=repo, position=position)
                       for position, repo in enumerate(order, 1))
    if inserts:
        op.bulk_insert(table, inserts)


def downgrade() -> None:
    op.drop_table("plan_repositories")
