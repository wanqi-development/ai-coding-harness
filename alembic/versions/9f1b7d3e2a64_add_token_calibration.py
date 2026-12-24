"""Store shadow token samples and per-route calibration profiles."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "9f1b7d3e2a64"
down_revision = "45a8c12bad90"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "token_usage_samples",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("attempt_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("logical_call_id", sa.Uuid(), nullable=False),
        sa.Column("calibration_key", sa.String(64), nullable=False),
        sa.Column("route_identity", postgresql.JSONB(), nullable=False),
        sa.Column("requested_model", sa.Text(), nullable=False),
        sa.Column("resolved_model", sa.Text()),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("legacy_raw_tokens", sa.BigInteger(), nullable=False),
        sa.Column("legacy_calibrated_tokens", sa.BigInteger(), nullable=False),
        sa.Column("estimated_tokens", sa.BigInteger(), nullable=False),
        sa.Column("calibrated_tokens", sa.BigInteger(), nullable=False),
        sa.Column("conservative_tokens", sa.BigInteger(), nullable=False),
        sa.Column("profile_version", sa.BigInteger(), nullable=False),
        sa.Column("ratio", sa.Float(), nullable=False),
        sa.Column("margin", sa.Float(), nullable=False),
        sa.Column("actual_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column("cached_input_tokens", sa.BigInteger()),
        sa.Column("usage_source", sa.String(32)),
        sa.Column("eligible", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("skip_reason", sa.String(48)),
        sa.CheckConstraint(
            "NOT eligible OR (estimated_tokens >= 1000 AND actual_tokens IS NOT NULL AND actual_tokens > 0)",
            name="ck_token_usage_eligible_counts",
        ),
    )
    op.create_index(
        "ix_token_usage_calibration_window",
        "token_usage_samples",
        ["calibration_key", sa.text("completed_at DESC"), sa.text("id DESC")],
        postgresql_where=sa.text("eligible IS TRUE"),
    )
    op.create_table(
        "token_calibration_profiles",
        sa.Column("calibration_key", sa.String(64), primary_key=True),
        sa.Column("version", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("sample_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("estimated_sum", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("actual_sum", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("ratio", sa.Float(), nullable=False, server_default="1"),
        sa.Column("p95", sa.Float(), nullable=False, server_default="0"),
        sa.Column("margin", sa.Float(), nullable=False, server_default="0.25"),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("sample_count BETWEEN 0 AND 50", name="ck_token_profile_window_size"),
    )


def downgrade():
    op.drop_table("token_calibration_profiles")
    op.drop_table("token_usage_samples")
