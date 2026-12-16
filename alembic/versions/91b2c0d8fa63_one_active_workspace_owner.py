"""Only one active session may own a persistent workspace."""

import sqlalchemy as sa

from alembic import op

revision = "91b2c0d8fa63"
down_revision = "7ac2e438b901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "sessions_active_workspace_uq", "sessions", ["workspace_id"], unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    op.drop_index("sessions_active_workspace_uq", table_name="sessions")
