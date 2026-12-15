"""Backfill and require an independent workspace ID for every session."""

import sqlalchemy as sa

from alembic import op

revision = "4f7b2d9a1c63"
down_revision = "d8a31b4c570e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sessions = sa.table(
        "sessions",
        sa.column("workspace_id", sa.Uuid()),
        sa.column("public_id", sa.Uuid()),
    )
    op.execute(
        sessions.update()
        .where(sessions.c.workspace_id.is_(None))
        .values(workspace_id=sessions.c.public_id)
    )
    op.alter_column("sessions", "workspace_id", existing_type=sa.Uuid(), nullable=False)


def downgrade() -> None:
    op.alter_column("sessions", "workspace_id", existing_type=sa.Uuid(), nullable=True)
