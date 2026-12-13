"""Allow archiving without creating a successor session."""

import sqlalchemy as sa
from alembic import op

revision = "a12c659e483b"
down_revision = "734b6ea720e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("session_archives", "successor_session_id",
                    existing_type=sa.BigInteger(), nullable=True)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT count(*) FROM session_archives WHERE successor_session_id IS NULL"
    )):
        raise RuntimeError("Archives without a successor cannot be represented by the old schema.")
    op.alter_column("session_archives", "successor_session_id",
                    existing_type=sa.BigInteger(), nullable=False)
