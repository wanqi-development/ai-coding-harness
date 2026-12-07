"""Normalize published Skill packages and add session-owned drafts."""

import sqlalchemy as sa

from ai_coding_harness.db.skill_schema import upgrade_skill_schema
from alembic import op

revision = "65ce398b8f14"
down_revision = "2bf7a41967db"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    upgrade_skill_schema(connection)
    if connection.dialect.name != "sqlite":
        op.alter_column("git_approvals", "choice", existing_type=sa.String(32), type_=sa.String(96))


def downgrade() -> None:
    raise RuntimeError("Restore a pre-upgrade backup to preserve Skill drafts and file data.")
