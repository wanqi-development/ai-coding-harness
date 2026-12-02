"""Opt-in isolated execution for newly approved structured plans."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "78e610ff1f7a"
down_revision = ("15bf534e0c83", "6b093e3a274c")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "plans",
        sa.Column("parallel_execution", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    validation_type = sa.JSON().with_variant(JSONB(), "postgresql")
    op.add_column("plans", sa.Column("parallel_validation", validation_type, nullable=True))


def downgrade() -> None:
    op.drop_column("plans", "parallel_validation")
    op.drop_column("plans", "parallel_execution")
