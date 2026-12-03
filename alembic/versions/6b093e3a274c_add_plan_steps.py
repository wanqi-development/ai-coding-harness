"""Store structured plan steps independently."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "6b093e3a274c"
down_revision = "f1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(JSONB(), "postgresql")
    op.add_column(
        "plans",
        sa.Column("format_version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_table(
        "plan_steps",
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("plans.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("step_id", sa.String(32), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("depends_on", json_type, nullable=False),
        sa.Column("write_scope", json_type, nullable=False),
        sa.Column("content_md", sa.Text(), nullable=True),
        sa.Column("done_criteria", json_type, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("evidence", json_type, nullable=True),
        sa.UniqueConstraint("plan_id", "position"),
    )


def downgrade() -> None:
    op.drop_table("plan_steps")
    op.drop_column("plans", "format_version")
