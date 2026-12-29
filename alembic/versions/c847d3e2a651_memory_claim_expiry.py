"""Persist each repository memory writer's expiry. Older claims retain their legacy timeout."""

import sqlalchemy as sa

from alembic import op

revision = "c847d3e2a651"
down_revision = "b76de94ac102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("repository_memory_states", sa.Column("claim_expires_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("repository_memory_states", "claim_expires_at")
