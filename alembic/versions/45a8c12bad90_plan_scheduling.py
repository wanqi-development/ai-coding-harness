"""Plan summaries, limits and step claim ownership."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "45a8c12bad90"
down_revision = "b26e05c1d742"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("plans", sa.Column("summary", sa.Text()))
    op.add_column("plans", sa.Column("max_parallelism", sa.Integer()))
    op.add_column("plan_steps", sa.Column("read_scope", JSONB()))
    op.add_column("plan_steps", sa.Column("execution_token", sa.String(32)))


def downgrade():
    op.drop_column("plan_steps", "execution_token")
    op.drop_column("plan_steps", "read_scope")
    op.drop_column("plans", "max_parallelism")
    op.drop_column("plans", "summary")
