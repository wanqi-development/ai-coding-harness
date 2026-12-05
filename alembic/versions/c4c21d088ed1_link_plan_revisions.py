"""Persist the original plan ID on revision drafts."""

import sqlalchemy as sa

from alembic import op

revision = "c4c21d088ed1"
down_revision = "78e610ff1f7a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("plans", sa.Column("replaces_plan_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("plans", "replaces_plan_id")
