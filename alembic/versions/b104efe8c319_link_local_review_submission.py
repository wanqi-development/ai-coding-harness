"""Keep the exact candidate of each local review, including repeated reviews."""

import sqlalchemy as sa

from alembic import op

revision = "b104efe8c319"
down_revision = "9f1b7d3e2a64"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("reviews", sa.Column("submission_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        "reviews_submission_fk", "reviews", "task_submissions", ["submission_id"], ["id"], ondelete="SET NULL",
    )


def downgrade():
    op.drop_constraint("reviews_submission_fk", "reviews", type_="foreignkey")
    op.drop_column("reviews", "submission_id")
