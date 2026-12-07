"""Add platform skills, versions, and role assignments."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "a3485d21ebfc"
down_revision = "78e610ff1f7a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_skills",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("current_version", sa.Integer, nullable=False),
        sa.Column("created_by", sa.BigInteger, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_table(
        "platform_skill_versions",
        sa.Column(
            "skill_name",
            sa.String(64),
            sa.ForeignKey("platform_skills.name", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("version", sa.Integer, primary_key=True),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("document", sa.Text, nullable=False),
        sa.Column("references", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("trial_passed", sa.Boolean),
        sa.Column("creation_run_id", sa.String(36), nullable=False, unique=True),
        sa.Column("published_by", sa.BigInteger, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column(
            "published_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_table(
        "platform_skill_roles",
        sa.Column(
            "skill_name",
            sa.String(64),
            sa.ForeignKey("platform_skills.name", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("role", sa.String(24), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("platform_skill_roles")
    op.drop_table("platform_skill_versions")
    op.drop_table("platform_skills")
