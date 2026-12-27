"""Separate work task ownership and per-repository delivery on fresh installations."""

from alembic import op

revision = "a312ce05f197"
down_revision = "74c13bd92a60"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE work_tasks ADD COLUMN source text NOT NULL DEFAULT 'document',
            ADD CONSTRAINT work_tasks_plan_uq UNIQUE(plan_id);
        CREATE TABLE work_task_repositories (
            task_id bigint NOT NULL REFERENCES work_tasks(id) ON DELETE CASCADE,
            session_repo_id bigint NOT NULL REFERENCES session_repositories(id),
            PRIMARY KEY(task_id, session_repo_id),
            git_platform text NOT NULL, owner text NOT NULL, repo text NOT NULL,
            branch text NOT NULL DEFAULT '', base_ref text NOT NULL DEFAULT '',
            base_commit text NOT NULL DEFAULT '', prepared boolean NOT NULL DEFAULT false,
            delivery_status text NOT NULL DEFAULT 'active',
            latest_commit_sha text NOT NULL DEFAULT '', latest_head_sha text NOT NULL DEFAULT '',
            pull_request_id bigint REFERENCES pull_requests(id) ON DELETE SET NULL,
            CONSTRAINT work_task_pull_uq UNIQUE(pull_request_id),
            created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE task_submissions DROP CONSTRAINT task_submissions_task_commit_uq,
            ADD COLUMN session_repo_id bigint NOT NULL,
            ADD CONSTRAINT task_submissions_task_commit_uq UNIQUE(task_id, session_repo_id, commit_sha),
            ADD CONSTRAINT submission_repository_fk FOREIGN KEY(task_id, session_repo_id)
            REFERENCES work_task_repositories(task_id,session_repo_id) ON DELETE CASCADE ON UPDATE CASCADE;
        ALTER TABLE work_tasks DROP COLUMN git_platform, DROP COLUMN owner, DROP COLUMN repo,
            DROP COLUMN branch, DROP COLUMN base_ref, DROP COLUMN latest_commit_sha,
            DROP COLUMN latest_head_sha, DROP COLUMN pull_request_id, DROP COLUMN session_repo_id;
    """)


def downgrade():
    raise NotImplementedError("A multi-repository task cannot be flattened without data loss.")
