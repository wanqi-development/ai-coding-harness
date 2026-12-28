"""Track repository memory publication and PR discovery separately from Git sync."""

from alembic import op

revision = "da7b4e028c36"
down_revision = "c8e4a1f97b62"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE repository_memory_states (
            repository_id bigint PRIMARY KEY REFERENCES repository_identities(id) ON DELETE CASCADE,
            config_user_id bigint REFERENCES users(id) ON DELETE SET NULL,
            base_ref text NOT NULL,
            commit_sha text,
            status text NOT NULL DEFAULT 'pending',
            version bigint NOT NULL DEFAULT 0,
            initialized_at timestamptz,
            refreshed_at timestamptz,
            pr_scanned_until timestamptz,
            last_error text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT repo_memory_base_ck CHECK (base_ref ~ '[^[:space:]]' AND version >= 0),
            CONSTRAINT repo_memory_status_ck CHECK
                (status IN ('pending','initializing','ready','refreshing','failed')),
            CONSTRAINT repo_memory_publication_ck CHECK (
                (commit_sha IS NULL AND initialized_at IS NULL AND refreshed_at IS NULL
                 AND status IN ('pending','initializing','failed')) OR
                (commit_sha IS NOT NULL AND commit_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'
                 AND initialized_at IS NOT NULL AND refreshed_at IS NOT NULL
                 AND status IN ('ready','refreshing','failed'))
            )
        );

        ALTER TABLE pull_requests
            ADD COLUMN merged_at timestamptz,
            ADD COLUMN merge_commit_sha text,
            ADD COLUMN memory_status text,
            ADD COLUMN memory_synced_at timestamptz,
            ADD CONSTRAINT pull_requests_memory_status_ck CHECK (
                memory_status IS NULL OR (state = 'merged' AND memory_status IN
                ('pending','processing','completed','failed','skipped'))
            ),
            ADD CONSTRAINT pull_requests_memory_synced_ck CHECK (
                (memory_status IS NOT DISTINCT FROM 'completed') = (memory_synced_at IS NOT NULL)
            );

        -- Neither a synced workspace nor a PR history entry proves publication.
        UPDATE pull_requests SET memory_status='pending' WHERE state='merged';
    """)


def downgrade():
    op.execute("""
        ALTER TABLE pull_requests
            DROP CONSTRAINT pull_requests_memory_synced_ck,
            DROP CONSTRAINT pull_requests_memory_status_ck,
            DROP COLUMN memory_synced_at,
            DROP COLUMN memory_status,
            DROP COLUMN merge_commit_sha,
            DROP COLUMN merged_at;
        DROP TABLE repository_memory_states;
    """)
