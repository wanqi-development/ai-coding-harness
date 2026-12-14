"""Register previously bound repositories for each session owner."""

from alembic import op

from ai_coding_harness.db.models import RegisteredRepository

revision = "c41f9509d2e7"
down_revision = "db32b851f0c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    RegisteredRepository.__table__.create(op.get_bind())
    op.execute("""
        INSERT INTO registered_repositories (user_id, repository_id, url, display_name)
        SELECT user_id, repository_id, url, display_name
        FROM (
            SELECT s.user_id, b.repository_id, b.url, substr(i.name_key, 1, 120) AS display_name,
                   row_number() OVER (PARTITION BY s.user_id, b.repository_id ORDER BY b.id) AS rank
            FROM session_repositories b
            JOIN sessions s ON s.id = b.session_id
            JOIN repository_identities i ON i.id = b.repository_id
            JOIN users u ON u.id = s.user_id
        ) AS bindings
        WHERE rank = 1
    """)


def downgrade() -> None:
    op.drop_table("registered_repositories")
