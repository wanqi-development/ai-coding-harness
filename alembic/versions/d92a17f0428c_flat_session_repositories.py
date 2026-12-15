"""Remove the session repository primary flag and alias."""

import sqlalchemy as sa
from alembic import op

revision = "d92a17f0428c"
down_revision = "b931e82c5120"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("session_repositories_primary_idx", table_name="session_repositories")
    op.drop_column("session_repositories", "alias")
    op.drop_column("session_repositories", "is_primary")


def downgrade() -> None:
    op.add_column("session_repositories", sa.Column("alias", sa.String(64), nullable=True))
    op.add_column("session_repositories", sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.execute("""
        UPDATE session_repositories AS b
        SET is_primary = true
        FROM repositories AS r, repository_identities AS i
        WHERE b.session_id = r.session_id AND b.repository_id = i.id
          AND i.platform = lower(r.platform) AND i.owner_key = lower(r.owner) AND i.name_key = lower(r.name)
    """)
    op.execute("UPDATE session_repositories SET alias = CASE WHEN is_primary THEN 'primary' ELSE 'repo-' || id END")
    op.alter_column("session_repositories", "alias", nullable=False)
    op.alter_column("session_repositories", "is_primary", server_default=None)
    op.create_unique_constraint("session_repositories_session_id_alias_key", "session_repositories", ["session_id", "alias"])
    op.create_index("session_repositories_primary_idx", "session_repositories", ["session_id"], unique=True,
                    postgresql_where=sa.text("is_primary"))
