"""Enforce task ownership and lifecycle after a lossless repository audit."""

from alembic import op

revision = "c8e4a1f97b62"
down_revision = "a312ce05f197"
branch_labels = None
depends_on = None


# Shared by the read-only preflight and the locked migration. No application imports.
AUDIT = """
WITH bindings AS (
    SELECT r.*, t.session_id, t.plan_id, t.status, b.session_id AS bound_session,
           i.platform, i.owner_key, i.name_key, p.platform AS pr_platform,
           p.repo_owner, p.repo_name, p.source AS pr_source, p.state, p.plan_id AS pr_plan
    FROM work_task_repositories r
    JOIN work_tasks t ON t.id = r.task_id
    LEFT JOIN session_repositories b ON b.id = r.session_repo_id
    LEFT JOIN repository_identities i ON i.id = b.repository_id
    LEFT JOIN pull_requests p ON p.id = r.pull_request_id
), problems AS (
    SELECT t.id AS task_id, NULL::bigint AS session_repo_id, issue
    FROM work_tasks t
    LEFT JOIN sessions s ON s.id = t.session_id
    LEFT JOIN users u ON u.id = t.user_id
    LEFT JOIN plans p ON p.id = t.plan_id
    CROSS JOIN LATERAL (VALUES
        ('ownership', u.id IS NULL OR s.id IS NULL OR s.user_id IS DISTINCT FROM t.user_id),
        ('plan_session', t.plan_id IS NOT NULL AND p.session_id IS DISTINCT FROM t.session_id),
        ('status', t.status NOT IN ('active','pr_open','closed','cancelled','merged')),
        ('finished_at', (t.status IN ('active','pr_open')) <> (t.finished_at IS NULL)),
        ('missing_repository', NOT EXISTS (SELECT FROM bindings r WHERE r.task_id=t.id)),
        ('missing_pr', (t.status='pr_open' OR t.source='pr') AND NOT EXISTS (
            SELECT FROM bindings r WHERE r.task_id=t.id AND r.pull_request_id IS NOT NULL)),
        ('unconfirmed_merge', t.status='merged' AND EXISTS (
            SELECT FROM bindings r WHERE r.task_id=t.id AND r.state IS DISTINCT FROM 'merged')),
        ('active_all_merged', t.status IN ('active','pr_open') AND NOT EXISTS (
            SELECT FROM bindings r WHERE r.task_id=t.id AND r.state IS DISTINCT FROM 'merged')),
        ('missing_plan_repository', EXISTS (
            SELECT FROM plan_repositories b WHERE b.plan_id=t.plan_id AND NOT EXISTS (
                SELECT FROM bindings r WHERE r.task_id=t.id AND r.session_repo_id=b.session_repo_id)))
    ) AS checks(issue, bad) WHERE bad
    UNION ALL
    SELECT task_id, session_repo_id, issue FROM bindings r
    CROSS JOIN LATERAL (VALUES
        ('repository_session', bound_session IS DISTINCT FROM session_id),
        ('repository_identity', (lower(git_platform),lower(owner),lower(repo))
            IS DISTINCT FROM (platform,owner_key,name_key)),
        ('plan_repository', plan_id IS NOT NULL AND NOT EXISTS (
            SELECT FROM plan_repositories b WHERE b.plan_id=r.plan_id AND b.session_repo_id=r.session_repo_id)),
        ('prepared_baseline', prepared AND NOT (branch ~ '[^[:space:]]' AND base_ref ~ '[^[:space:]]'
            AND base_commit ~ '[^[:space:]]')),
        ('pr_identity', pull_request_id IS NOT NULL AND
            (pr_platform,lower(repo_owner),lower(repo_name)) IS DISTINCT FROM (platform,owner_key,name_key)),
        ('pr_source', pull_request_id IS NOT NULL AND
            (pr_source IS NULL OR pr_source NOT IN ('agent','legacy_agent','external')
             OR (pr_plan IS NOT NULL AND pr_plan IS DISTINCT FROM plan_id)
             OR (pr_source='external' AND plan_id IS NOT NULL))),
        ('pr_state', pull_request_id IS NOT NULL AND
            (state IS NULL OR state NOT IN ('open','closed','merged')
             OR (state='open' AND status IN ('closed','cancelled')))),
        ('legacy_merge', delivery_status='merged' AND state IS DISTINCT FROM 'merged')
    ) AS checks(issue,bad) WHERE bad
    UNION ALL
    SELECT s.task_id, s.session_repo_id, 'orphan_submission_id=' || s.id
    FROM task_submissions s LEFT JOIN bindings r USING (task_id,session_repo_id)
    WHERE r.task_id IS NULL
)
SELECT task_id,session_repo_id,issue FROM problems ORDER BY 1,2,3
"""


def upgrade():
    db = op.get_bind()
    db.exec_driver_sql("""
        LOCK TABLE users, sessions, plans, plan_repositories, repository_identities,
            session_repositories, work_tasks, work_task_repositories, task_submissions,
            pull_requests IN SHARE ROW EXCLUSIVE MODE
    """)
    issues = db.exec_driver_sql(AUDIT).all()
    if issues:
        details = "; ".join(f"task_id={task} session_repo_id={repo}: {kind}" for task, repo, kind in issues)
        raise RuntimeError(f"WorkTask preflight failed: {details}")
    op.execute("""
        UPDATE plans p SET status='closed', finished_at=t.finished_at, updated_at=now()
        FROM work_tasks t WHERE t.plan_id=p.id AND t.status IN ('closed','cancelled')
            AND p.status NOT IN ('done','closed');
        UPDATE work_tasks SET status=CASE status WHEN 'pr_open' THEN 'active' ELSE 'closed' END
            WHERE status IN ('pr_open','cancelled');
        ALTER TABLE work_tasks
            DROP CONSTRAINT work_tasks_user_id_fkey, DROP CONSTRAINT work_tasks_session_id_fkey,
            ALTER COLUMN user_id SET NOT NULL, ALTER COLUMN session_id SET NOT NULL,
            ADD CONSTRAINT work_tasks_user_id_fkey FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE RESTRICT,
            ADD CONSTRAINT work_tasks_session_id_fkey FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE RESTRICT,
            ADD CONSTRAINT work_tasks_status_ck CHECK (status IN ('active','merged','closed')),
            ADD CONSTRAINT work_tasks_finished_ck CHECK ((status='active') = (finished_at IS NULL)),
            DROP COLUMN source;
        COMMENT ON COLUMN work_tasks.user_id IS '所属用户';
        COMMENT ON COLUMN work_tasks.status IS 'active / merged / closed';
        ALTER TABLE work_task_repositories
            ADD CONSTRAINT work_task_repositories_prepared_ck CHECK (
                NOT prepared OR (branch ~ '[^[:space:]]' AND base_ref ~ '[^[:space:]]'
                                  AND base_commit ~ '[^[:space:]]')),
            DROP COLUMN git_platform, DROP COLUMN owner, DROP COLUMN repo, DROP COLUMN delivery_status;
    """)


def downgrade():
    raise NotImplementedError("Restore the pre-upgrade backup to recover the dropped task fields.")
