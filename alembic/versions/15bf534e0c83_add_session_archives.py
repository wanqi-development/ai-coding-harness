"""Add session archives and persistent workspace identities."""

import sqlalchemy as sa

from alembic import op

revision = "15bf534e0c83"
down_revision = "0c5f7b9d2e41"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("workspace_id", sa.Uuid(), nullable=True))
    op.create_table(
        "session_archives",
        sa.Column("session_id", sa.BigInteger(), nullable=False),
        sa.Column("successor_session_id", sa.BigInteger(), nullable=False),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("record_count", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["successor_session_id"], ["sessions.id"]),
        sa.PrimaryKeyConstraint("session_id"),
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM session_archives) THEN
                RAISE EXCEPTION 'Restore a pre-archive backup to downgrade with archived sessions';
            END IF;
        END $$
        """
    )
    op.drop_table("session_archives")
    op.drop_column("sessions", "workspace_id")
