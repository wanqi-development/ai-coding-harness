"""Separate work task ownership and per-repository delivery while preserving existing submissions."""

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

        -- Some tasks predate session lineage. Only infer a missing session when
        -- one matching binding existed during the task's creation, respecting PR ownership.
        WITH recovered AS (
            SELECT t.id, min(s.id) AS session_id
            FROM work_tasks t
            JOIN repository_identities r ON r.platform = lower(t.git_platform)
                AND r.owner_key = lower(t.owner) AND r.name_key = lower(t.repo)
            JOIN session_repositories b ON b.repository_id = r.id
            JOIN sessions s ON s.id = b.session_id AND s.user_id = t.user_id
            LEFT JOIN pull_requests pr ON pr.id = t.pull_request_id
            WHERE t.session_id IS NULL AND t.session_repo_id IS NULL AND t.plan_id IS NULL
              AND (pr.session_id IS NULL OR pr.session_id = s.id)
              AND s.created_at <= t.created_at
              AND (s.status = 'active' OR s.updated_at >= t.created_at)
              AND NOT EXISTS (
                  SELECT 1 FROM session_archives a
                  WHERE a.session_id = s.id AND a.created_at < t.created_at
              )
            GROUP BY t.id HAVING count(*) = 1
        )
        UPDATE work_tasks t SET session_id = recovered.session_id
        FROM recovered WHERE t.id = recovered.id;

        -- Resolve only the original repository before adding other plan repositories.
        -- Both repository identity and (session_id, repository_id) are unique.
        INSERT INTO work_task_repositories (
            task_id, session_repo_id, git_platform, owner, repo, branch, base_ref,
            delivery_status, latest_commit_sha, latest_head_sha, pull_request_id, created_at, updated_at
        )
        SELECT t.id, b.id, t.git_platform, t.owner, t.repo, t.branch, t.base_ref,
               t.status, t.latest_commit_sha, t.latest_head_sha, t.pull_request_id, t.created_at, t.updated_at
        FROM work_tasks t
        LEFT JOIN plans p ON p.id = t.plan_id
        LEFT JOIN session_repositories original ON original.id = t.session_repo_id
        JOIN repository_identities r ON r.platform = lower(t.git_platform)
            AND r.owner_key = lower(t.owner) AND r.name_key = lower(t.repo)
        JOIN session_repositories b ON b.repository_id = r.id
            AND (b.id = t.session_repo_id OR t.session_repo_id IS NULL)
            AND b.session_id = coalesce(t.session_id, p.session_id, original.session_id)
        JOIN sessions s ON s.id = b.session_id AND s.user_id = t.user_id
        WHERE t.plan_id IS NULL OR (p.session_id = s.id AND EXISTS (
            SELECT 1 FROM plan_repositories pr WHERE pr.plan_id = p.id AND pr.session_repo_id = b.id
        ));

        DO $$
        DECLARE missing_id bigint;
        BEGIN
            SELECT min(id) INTO missing_id FROM work_tasks t
            WHERE NOT EXISTS (SELECT 1 FROM work_task_repositories r WHERE r.task_id = t.id);
            IF missing_id IS NOT NULL THEN
                RAISE EXCEPTION 'Cannot resolve original session repository for task_id=%', missing_id;
            END IF;
        END $$;

        UPDATE work_tasks t SET session_id = b.session_id,
            source = CASE WHEN t.plan_id IS NOT NULL THEN 'plan'
                          WHEN t.pull_request_id IS NOT NULL THEN 'pr' ELSE 'document' END
        FROM work_task_repositories r JOIN session_repositories b ON b.id = r.session_repo_id
        WHERE r.task_id = t.id;

        ALTER TABLE task_submissions ADD COLUMN session_repo_id bigint;
        UPDATE task_submissions s SET session_repo_id = r.session_repo_id
        FROM work_task_repositories r WHERE r.task_id = s.task_id;
        ALTER TABLE task_submissions ALTER COLUMN session_repo_id SET NOT NULL,
            DROP CONSTRAINT task_submissions_task_commit_uq,
            ADD CONSTRAINT task_submissions_task_commit_uq UNIQUE(task_id, session_repo_id, commit_sha),
            ADD CONSTRAINT submission_repository_fk FOREIGN KEY(task_id, session_repo_id)
            REFERENCES work_task_repositories(task_id,session_repo_id) ON DELETE CASCADE ON UPDATE CASCADE;

        INSERT INTO work_task_repositories (task_id, session_repo_id, git_platform, owner, repo)
        SELECT t.id, b.id, r.platform, r.owner_key, r.name_key
        FROM work_tasks t
        JOIN plan_repositories pr ON pr.plan_id = t.plan_id
        JOIN session_repositories b ON b.id = pr.session_repo_id AND b.session_id = t.session_id
        JOIN repository_identities r ON r.id = b.repository_id
        ON CONFLICT (task_id, session_repo_id) DO NOTHING;

        UPDATE work_tasks t SET status = 'pr_open', finished_at = NULL
        WHERE t.status = 'merged' AND EXISTS (
            SELECT 1 FROM work_task_repositories r WHERE r.task_id = t.id AND r.delivery_status <> 'merged'
        );

        ALTER TABLE work_tasks DROP COLUMN git_platform, DROP COLUMN owner, DROP COLUMN repo,
            DROP COLUMN branch, DROP COLUMN base_ref, DROP COLUMN latest_commit_sha,
            DROP COLUMN latest_head_sha, DROP COLUMN pull_request_id, DROP COLUMN session_repo_id;
    """)


def downgrade():
    raise NotImplementedError("A multi-repository task cannot be flattened without data loss.")
