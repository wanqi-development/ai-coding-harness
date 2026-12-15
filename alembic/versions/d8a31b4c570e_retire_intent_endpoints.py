"""Retire old intent selectors, leaving providers and classifiers intact."""

import sqlalchemy as sa
from alembic import op

revision = "d8a31b4c570e"
down_revision = "7cd1f430aa62"
branch_labels = None
depends_on = None


def upgrade() -> None:
    endpoints = sa.table("model_endpoints", sa.column("agent", sa.String))
    op.execute(endpoints.delete().where(endpoints.c.agent.in_(("jev", "intent_mode"))))


def downgrade() -> None:
    # Deleted credentials cannot be reconstructed.
    pass
