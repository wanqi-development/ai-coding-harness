"""Persist encrypted environment variables for registered repositories and sessions."""

from alembic import op

import sqlalchemy as sa

revision = "6197c8de27f0"
down_revision = "c41f9509d2e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "command_environment_variables",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", sa.BigInteger(), sa.ForeignKey("sessions.id", ondelete="CASCADE")),
        sa.Column("repository_id", sa.BigInteger()),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("(session_id IS NULL) <> (repository_id IS NULL)", name="command_env_one_scope"),
        sa.ForeignKeyConstraint(["user_id", "repository_id"],
                                ["registered_repositories.user_id", "registered_repositories.repository_id"],
                                ondelete="CASCADE"),
        sa.UniqueConstraint("session_id", "name", name="command_env_session_name_uq"),
        sa.UniqueConstraint("user_id", "repository_id", "name", name="command_env_repository_name_uq"),
    )


def downgrade() -> None:
    op.drop_table("command_environment_variables")
