"""Keep one durable assistant snapshot per session and run."""

import sqlalchemy as sa
from alembic import op

revision = "db32b851f0c6"
down_revision = "bd971ae30c84"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("session_records", sa.Column("run_id", sa.String(64), nullable=True))
    op.create_unique_constraint("session_records_session_run_uq", "session_records", ["session_id", "run_id"])


def downgrade() -> None:
    op.drop_constraint("session_records_session_run_uq", "session_records", type_="unique")
    op.drop_column("session_records", "run_id")
