"""Track repository memory by published commit, independently of PRs."""

from alembic import op

revision = "ea1f57bd6924"
down_revision = "da7b4e028c36"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE pull_requests
            DROP CONSTRAINT pull_requests_memory_synced_ck,
            DROP CONSTRAINT pull_requests_memory_status_ck,
            DROP COLUMN memory_status,
            DROP COLUMN memory_synced_at;
        ALTER TABLE repository_memory_states DROP COLUMN pr_scanned_until;
    """)


def downgrade():
    # Restoring the old schema cannot recreate historical coverage or scan times.
    op.execute("""
        ALTER TABLE repository_memory_states ADD COLUMN pr_scanned_until timestamptz;
        ALTER TABLE pull_requests
            ADD COLUMN memory_status text,
            ADD COLUMN memory_synced_at timestamptz,
            ADD CONSTRAINT pull_requests_memory_status_ck CHECK (
                memory_status IS NULL OR (state = 'merged' AND memory_status IN
                    ('pending','processing','completed','failed','skipped'))
            ),
            ADD CONSTRAINT pull_requests_memory_synced_ck CHECK (
                (memory_status IS NOT DISTINCT FROM 'completed') = (memory_synced_at IS NOT NULL)
            );
    """)
