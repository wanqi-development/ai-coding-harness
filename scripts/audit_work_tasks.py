"""Read-only preflight for a312ce05f197 -> c8e4a1f97b62. Print identifiers only."""

from pathlib import Path

from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from ai_coding_harness.config import get_settings

INVENTORY = """
SELECT t.id, t.user_id, t.session_id, t.status, t.plan_id, p.status,
       r.session_repo_id, b.repository_id, r.prepared, r.pull_request_id, pr.source, pr.state,
       (SELECT count(*) FROM task_submissions x
        WHERE x.task_id=t.id AND x.session_repo_id=r.session_repo_id) AS submissions
FROM work_tasks t
LEFT JOIN plans p ON p.id=t.plan_id
LEFT JOIN work_task_repositories r ON r.task_id=t.id
LEFT JOIN session_repositories b ON b.id=r.session_repo_id
LEFT JOIN pull_requests pr ON pr.id=r.pull_request_id
ORDER BY t.id, r.session_repo_id
"""


def main():
    revision = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_revision("c8e4a1f97b62")
    engine = create_engine(get_settings().postgres_async_url, connect_args={"connect_timeout": 10})
    with engine.connect() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.exec_driver_sql("SET LOCAL statement_timeout = '30s'")
        current = db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        if current != revision.down_revision:
            raise SystemExit(f"Expected {revision.down_revision}, found {current}")
        print("task user session status plan plan_status binding repository prepared pull source state submissions")
        for row in db.exec_driver_sql(INVENTORY):
            print(*row)
        issues = db.exec_driver_sql(revision.module.AUDIT).all()
        for task, repo, issue in issues:
            print(f"BLOCK task_id={task} session_repo_id={repo} {issue}")
        print(f"Blockers: {len(issues)}")
        return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
