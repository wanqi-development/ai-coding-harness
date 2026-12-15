"""Add a normalized repository catalog and backfill existing primary bindings."""

import sqlalchemy as sa
from alembic import op
import sqlalchemy as sa

from ai_coding_harness.db.models import RepositoryIdentity

revision = "19f4c7e526a8"
down_revision = "7d6e15c04c8b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    RepositoryIdentity.__table__.create(connection)
    op.create_table(
        "session_repositories",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("session_id", sa.BigInteger(), sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("repository_id", sa.BigInteger(), sa.ForeignKey("repository_identities.id"), nullable=False),
        sa.Column("alias", sa.String(64), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("is_primary", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("session_id", "repository_id"),
        sa.UniqueConstraint("session_id", "alias"),
    )
    op.create_index("ix_session_repositories_repository_id", "session_repositories", ["repository_id"])
    op.create_index("session_repositories_primary_idx", "session_repositories", ["session_id"], unique=True,
                    postgresql_where=sa.text("is_primary"), sqlite_where=sa.text("is_primary"))
    op.execute("""
        INSERT INTO repository_identities (platform, owner_key, name_key)
        SELECT DISTINCT lower(platform), lower(owner), lower(name) FROM repositories
    """)
    op.execute("""
        INSERT INTO session_repositories (session_id, repository_id, alias, url, is_primary)
        SELECT r.session_id, i.id, 'primary',
               'https://' || CASE WHEN i.platform = 'github' THEN 'github.com' ELSE 'gitee.com' END
                   || '/' || r.owner || '/' || r.name,
               true
        FROM repositories r JOIN repository_identities i
          ON i.platform = lower(r.platform)
         AND i.owner_key = lower(r.owner) AND i.name_key = lower(r.name)
    """)


def downgrade() -> None:
    op.drop_table("session_repositories")
    op.drop_table("repository_identities")
