"""Add a normalized repository catalog and backfill existing primary bindings."""

from alembic import op

from ai_coding_harness.db.models import RepositoryIdentity, SessionRepository

revision = "19f4c7e526a8"
down_revision = "7d6e15c04c8b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    RepositoryIdentity.__table__.create(connection)
    SessionRepository.__table__.create(connection)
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
