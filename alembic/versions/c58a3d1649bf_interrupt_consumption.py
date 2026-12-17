"""Keep the one-shot business decision claim separate from graph resume status."""

import sqlalchemy as sa

from alembic import op

revision = "c58a3d1649bf"
down_revision = "b60ad79e2f31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("interrupts", sa.Column("consumed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("interrupts", "consumed_at")
