"""Use plan_repositories for delivery and plan_steps for individual targets."""

from collections import defaultdict
from graphlib import CycleError, TopologicalSorter

import sqlalchemy as sa
from alembic import op

revision = "3ae42c7b91fd"
down_revision = "d92a17f0428c"
branch_labels = None
depends_on = None


def _order(plan_id, steps, targets):
    """Reconstruct only missing projections, keeping this migration independent of app code."""
    graph = {}
    for step in steps:
        target = targets[step.step_id]
        edges = graph.setdefault(target, {})
        for dependency in step.depends_on or ():
            if dependency not in targets:
                raise RuntimeError(f"Plan #{plan_id}: missing dependency {dependency}")
            if targets[dependency] != target:
                edges[targets[dependency]] = None
    try:
        return tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise RuntimeError(f"Plan #{plan_id}: cyclic repository dependencies") from exc


def _backfill(connection):
    bindings = defaultdict(dict)
    for row in connection.execute(sa.text("""
        SELECT b.session_id, b.id, i.owner_key, i.name_key
        FROM session_repositories b JOIN repository_identities i ON i.id = b.repository_id
    """)):
        bindings[row.session_id][row.id] = (row.owner_key, row.name_key)

    links = defaultdict(list)
    for row in connection.execute(sa.text("""
        SELECT plan_id, session_repo_id FROM plan_repositories ORDER BY plan_id, position
    """)):
        links[row.plan_id].append(row.session_repo_id)

    steps = defaultdict(list)
    for row in connection.execute(sa.text("""
        SELECT plan_id, step_id, session_repo_id, depends_on FROM plan_steps ORDER BY plan_id, position
    """).columns(depends_on=sa.JSON())):
        steps[row.plan_id].append(row)

    inserts, updates = [], []
    for plan in connection.execute(sa.text("SELECT id, session_id, owner, repo, status FROM plans")):
        available = bindings[plan.session_id]
        order = links[plan.id]
        rows = steps[plan.id]
        targets = {s.step_id: s.session_repo_id for s in rows}
        known = set(order) | (set(targets.values()) - {None})
        if not known.issubset(available):
            raise RuntimeError(f"Plan #{plan.id}: missing or foreign session repository {known - available.keys()}")
        if not rows and (order or plan.status == "draft"):
            # A draft with only a title/body has not selected any repositories yet.
            continue
        if not known or None in targets.values():
            # Never guess a missing step's owner in a multi-repository plan.
            if order:
                candidates = set(order)
            elif known:
                # A different, unbound step could target any repository in this session.
                candidates = set(available)
            else:
                candidates = {
                    key for key, identity in available.items()
                    if identity == (plan.owner.lower(), plan.repo.lower())
                }
            if len(candidates) != 1:
                raise RuntimeError(f"Plan #{plan.id}: cannot uniquely resolve repository in session {plan.session_id}")
            target, = candidates
            if rows:
                updates.append({"pid": plan.id, "target": target})
                targets = {key: value if value is not None else target for key, value in targets.items()}
            else:
                inserts.append({"pid": plan.id, "target": target, "position": 1})
                continue
        if order:
            if set(order) != set(targets.values()):
                raise RuntimeError(f"Plan #{plan.id}: repository list disagrees with step targets")
            continue
        inserts.extend(
            {"pid": plan.id, "target": target, "position": position}
            for position, target in enumerate(_order(plan.id, rows, targets), 1)
        )

    if updates:
        connection.execute(sa.text("""
            UPDATE plan_steps SET session_repo_id = :target WHERE plan_id = :pid AND session_repo_id IS NULL
        """), updates)
    if inserts:
        connection.execute(sa.text("""
            INSERT INTO plan_repositories (plan_id, session_repo_id, position) VALUES (:pid, :target, :position)
        """), inserts)


def upgrade() -> None:
    _backfill(op.get_bind())
    op.drop_column("plans", "owner")
    op.drop_column("plans", "repo")


def downgrade() -> None:
    # The former single-repository fields cannot represent every delivery stage.
    for column, key, legacy in (("owner", "owner_key", "owner"), ("repo", "name_key", "name")):
        op.add_column("plans", sa.Column(column, sa.Text(), nullable=False, server_default=""))
        op.execute(f"""
            UPDATE plans SET {column} = COALESCE((
                SELECT i.{key} FROM plan_repositories pr
                JOIN session_repositories b ON b.id = pr.session_repo_id
                JOIN repository_identities i ON i.id = b.repository_id
                WHERE pr.plan_id = plans.id AND b.session_id = plans.session_id
                ORDER BY pr.position LIMIT 1
            ), (SELECT r.{legacy} FROM repositories r
                WHERE r.session_id = plans.session_id), '')
        """)
        if op.get_bind().dialect.name != "sqlite":
            op.alter_column("plans", column, server_default=None)
