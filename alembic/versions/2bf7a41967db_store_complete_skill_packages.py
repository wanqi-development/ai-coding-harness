"""Store complete skill packages and backfill published Markdown references."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from ai_coding_harness.db.skill_bootstrap import backfill_skill_files
from alembic import op

revision = "2bf7a41967db"
down_revision = "e113d23ab174"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "platform_skill_versions",
        sa.Column("files", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True),
    )
    backfill_skill_files(op.get_bind())


def downgrade() -> None:
    op.drop_column("platform_skill_versions", "files")
