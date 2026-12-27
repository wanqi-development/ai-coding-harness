"""Exercise the repository split against the actual preceding PostgreSQL schema."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from tests.postgres_database import postgres_url


@pytest.fixture
def legacy():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    revision = scripts.get_revision("a312ce05f197")
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            for step in reversed(list(scripts.walk_revisions(head=revision.down_revision))):
                step.module.upgrade()
            db.exec_driver_sql("""
                INSERT INTO users(id, username) VALUES (1,'tester');
                INSERT INTO sessions(id, user_id, public_id, workspace_id)
                    VALUES (2,1,gen_random_uuid(),gen_random_uuid());
                INSERT INTO repository_identities(id, platform, owner_key, name_key)
                    VALUES (3,'github','team','api'), (4,'github','team','web');
                INSERT INTO session_repositories(id, session_id, repository_id, url)
                    VALUES (11,2,3,'https://github.com/team/api'), (12,2,4,'https://github.com/team/web');
                INSERT INTO plans(id, session_id, content) VALUES (7,2,'plan');
                INSERT INTO plan_repositories(plan_id,session_repo_id,position) VALUES (7,11,1),(7,12,2);
                INSERT INTO pull_requests(id,platform,repo_owner,repo_name,number)
                    VALUES (8,'github','team','api',10);
                INSERT INTO work_tasks(id,user_id,session_id,session_repo_id,git_platform,owner,repo,
                    requirement_summary,branch,base_ref,status,latest_commit_sha,latest_head_sha,plan_id,pull_request_id)
                VALUES (20,1,2,11,'github','team','api','code','feature','main','pr_open','b','c',7,8),
                       (21,1,2,NULL,'github','team','web','docs','docs','main','active','','',NULL,NULL);
                INSERT INTO task_submissions(id, task_id, commit_sha, head_sha, branch, summary)
                    VALUES (30,20,'a','a','feature','first'),(31,20,'b','c','feature','second');
            """)
            yield db, revision.module.upgrade
    finally:
        engine.dispose()


def test_upgrade_existing_submissions(legacy):
    db, upgrade = legacy
    upgrade()
    assert db.exec_driver_sql("""
        SELECT id,task_id,session_repo_id,commit_sha FROM task_submissions ORDER BY id
    """).all() == [(30, 20, 11, "a"), (31, 20, 11, "b")]
    assert db.exec_driver_sql("SELECT id, source FROM work_tasks ORDER BY id").all() == [
        (20, "plan"),
        (21, "document"),
    ]
    assert db.exec_driver_sql("""
        SELECT task_id,session_repo_id,branch,base_ref,delivery_status,latest_commit_sha,
               latest_head_sha,pull_request_id,prepared FROM work_task_repositories ORDER BY 1,2
    """).all() == [
        (20, 11, "feature", "main", "pr_open", "b", "c", 8, False),
        (20, 12, "", "", "active", "", "", None, False),
        (21, 12, "docs", "main", "active", "", "", None, False),
    ]
    for value in ("NULL", "999"):
        with pytest.raises(sa.exc.IntegrityError), db.begin_nested():
            db.exec_driver_sql(f"UPDATE task_submissions SET session_repo_id={value} WHERE id=30")


def test_unresolved_repository_rolls_back(legacy):
    db, upgrade = legacy
    db.exec_driver_sql("UPDATE work_tasks SET repo='missing' WHERE id=21")
    with pytest.raises(sa.exc.DBAPIError, match="task_id=21"), db.begin_nested():
        upgrade()
    assert db.exec_driver_sql("SELECT count(*) FROM task_submissions").scalar_one() == 2
    assert not sa.inspect(db).has_table("work_task_repositories")


def test_recover_plan_binding_without_marking_other_repos_merged(legacy):
    db, upgrade = legacy
    db.exec_driver_sql("""
        UPDATE work_tasks SET session_repo_id=NULL, session_id=NULL, status='merged', finished_at=now()
        WHERE id=20
    """)
    upgrade()
    assert db.exec_driver_sql(
        "SELECT session_id,status,finished_at FROM work_tasks WHERE id=20"
    ).one() == (2, "pr_open", None)
    assert (
        db.exec_driver_sql("SELECT DISTINCT session_repo_id FROM task_submissions").scalar_one()
        == 11
    )


def test_conflicting_binding_is_never_reassigned(legacy):
    db, upgrade = legacy
    db.exec_driver_sql("UPDATE work_tasks SET session_repo_id=12 WHERE id=20")
    with pytest.raises(sa.exc.DBAPIError, match="task_id=20"), db.begin_nested():
        upgrade()
    assert (
        db.exec_driver_sql("SELECT session_repo_id FROM work_tasks WHERE id=20").scalar_one() == 12
    )


@pytest.mark.parametrize("with_pr", [True, False])
def test_legacy_task_without_session(legacy, with_pr):
    db, upgrade = legacy
    db.exec_driver_sql("""
        UPDATE work_tasks SET session_id=NULL, session_repo_id=NULL, plan_id=NULL WHERE id=20;
        UPDATE pull_requests SET session_id=2 WHERE id=8;
        INSERT INTO sessions(id,user_id,public_id,workspace_id,status,created_at,updated_at)
        VALUES (3,1,gen_random_uuid(),gen_random_uuid(),'destroyed',now()-interval '2 days',now()-interval '1 day'),
               (4,1,gen_random_uuid(),gen_random_uuid(),'active',now()+interval '1 day',now()+interval '1 day');
        INSERT INTO session_repositories(id,session_id,repository_id,url)
        VALUES (13,3,3,'https://github.com/team/api'),(14,4,3,'https://github.com/team/api');
    """)
    if with_pr:
        db.exec_driver_sql("UPDATE sessions SET created_at=now() WHERE id=4")
    else:
        db.exec_driver_sql("UPDATE work_tasks SET pull_request_id=NULL WHERE id=20")
    upgrade()
    assert db.exec_driver_sql("SELECT session_id FROM work_tasks WHERE id=20").scalar_one() == 2
    assert (
        db.exec_driver_sql("SELECT DISTINCT session_repo_id FROM task_submissions").scalar_one()
        == 11
    )


def test_ambiguous_legacy_task_is_not_assigned(legacy):
    db, upgrade = legacy
    db.exec_driver_sql("""
        UPDATE work_tasks SET session_id=NULL WHERE id=21;
        INSERT INTO sessions(id,user_id,public_id,workspace_id)
        VALUES (3,1,gen_random_uuid(),gen_random_uuid());
        INSERT INTO session_repositories(id,session_id,repository_id,url)
        VALUES (13,3,4,'https://github.com/team/web');
    """)
    with pytest.raises(sa.exc.DBAPIError, match="task_id=21"), db.begin_nested():
        upgrade()


@pytest.fixture
def lifecycle(legacy):
    db, split = legacy
    split()
    db.exec_driver_sql("""
        UPDATE pull_requests SET state='open', source='agent', plan_id=7 WHERE id=8;
        UPDATE work_tasks SET status='cancelled',finished_at=now() WHERE id=21;
        UPDATE work_task_repositories SET prepared=true,base_commit='root'
            WHERE task_id=20 AND session_repo_id=11;
    """)
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    return db, scripts.get_revision("c8e4a1f97b62").module


def test_lifecycle_upgrade_preserves_receipts_and_enforces_guards(lifecycle):
    db, migration = lifecycle

    def facts():
        return [db.exec_driver_sql(sql).all() for sql in (
            "SELECT id,user_id,session_id,plan_id,finished_at FROM work_tasks ORDER BY id",
            """SELECT task_id,session_repo_id,repository_id,pull_request_id,branch,base_ref,base_commit,
                      latest_commit_sha,latest_head_sha,prepared FROM work_task_repositories
               JOIN session_repositories ON session_repositories.id=session_repo_id ORDER BY 1,2""",
            "SELECT * FROM task_submissions ORDER BY id",
            "SELECT * FROM pull_requests ORDER BY id",
        )]

    before = facts()
    migration.upgrade()
    assert facts() == before
    assert db.exec_driver_sql("SELECT id,status FROM work_tasks ORDER BY id").all() == [(20, "active"), (21, "closed")]
    assert "source" not in {c["name"] for c in sa.inspect(db).get_columns("work_tasks")}
    assert not {"git_platform", "owner", "repo", "delivery_status"} & {
        c["name"] for c in sa.inspect(db).get_columns("work_task_repositories")
    }
    for sql in (
        "DELETE FROM sessions WHERE id=2", "DELETE FROM users WHERE id=1",
        "UPDATE work_tasks SET user_id=NULL", "UPDATE work_tasks SET session_id=NULL",
        "UPDATE work_tasks SET status='pr_open' WHERE id=20",
        "UPDATE work_tasks SET finished_at=NULL WHERE id=21",
        "UPDATE work_tasks SET finished_at=now() WHERE id=20",
        "UPDATE work_task_repositories SET branch=' ' WHERE prepared",
        "UPDATE work_task_repositories SET base_commit=chr(9) WHERE prepared",
        "UPDATE work_task_repositories SET base_ref='' WHERE prepared",
    ):
        with pytest.raises(sa.exc.IntegrityError), db.begin_nested():
            db.exec_driver_sql(sql)


@pytest.mark.parametrize("status,expected", [("done", "done"), ("failed", "closed"), ("executing", "closed")])
def test_upgrade_closes_only_unfinished_plans(lifecycle, status, expected):
    db, migration = lifecycle
    db.exec_driver_sql("UPDATE pull_requests SET state='closed'")
    db.exec_driver_sql("UPDATE work_tasks SET status='closed',finished_at=now() WHERE id=20")
    db.execute(sa.text("UPDATE plans SET status=:status"), {"status": status})
    migration.upgrade()
    assert db.exec_driver_sql("SELECT status FROM plans WHERE id=7").scalar_one() == expected


def test_lifecycle_reports_all_blockers_before_any_change(lifecycle):
    db, migration = lifecycle
    db.exec_driver_sql("""
        UPDATE work_tasks SET user_id=NULL WHERE id=20;
        UPDATE work_tasks SET status='merged' WHERE id=21;
        UPDATE work_task_repositories SET owner='wrong',base_commit=' ' WHERE prepared;
        UPDATE pull_requests SET source='unknown';
        DELETE FROM work_task_repositories WHERE task_id=20 AND session_repo_id=12;
    """)
    with pytest.raises(RuntimeError) as error, db.begin_nested():
        migration.upgrade()
    for detail in ("task_id=20", "task_id=21", "ownership", "repository_identity", "missing_plan_repository",
                   "prepared_baseline", "pr_source", "unconfirmed_merge"):
        assert detail in str(error.value)
    assert db.exec_driver_sql("SELECT status FROM work_tasks WHERE id=20").scalar_one() == "pr_open"
    assert db.exec_driver_sql("SELECT count(source) FROM work_tasks").scalar_one() == 2


def test_lifecycle_ddl_failure_rolls_back_data(lifecycle):
    db, migration = lifecycle
    db.exec_driver_sql("ALTER TABLE work_task_repositories ADD CONSTRAINT work_task_repositories_prepared_ck CHECK(true)")
    with pytest.raises(sa.exc.ProgrammingError), db.begin_nested():
        migration.upgrade()
    assert db.exec_driver_sql("SELECT status,source FROM work_tasks WHERE id=21").one() == ("cancelled", "document")
    assert db.exec_driver_sql("SELECT count(*) FROM task_submissions").scalar_one() == 2


def test_lifecycle_preserves_eight_inferred_owners_across_both_revisions(legacy):
    db, split = legacy
    db.exec_driver_sql("""
        UPDATE pull_requests SET state='open',source='agent',plan_id=7 WHERE id=8;
        INSERT INTO work_tasks(id,user_id,session_id,session_repo_id,git_platform,owner,repo,
                               requirement_summary,branch,base_ref,status)
        SELECT n,1,NULL,NULL,'github','team','api','inferred','task-'||n,'main','active'
        FROM generate_series(101,108) n;
        INSERT INTO task_submissions(task_id,commit_sha,head_sha,branch,summary)
        SELECT n,'commit-'||n,'','task-'||n,'result' FROM generate_series(101,108) n;
    """)
    split()
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    scripts.get_revision("c8e4a1f97b62").module.upgrade()
    rows = db.exec_driver_sql("""
        SELECT t.id,t.user_id,t.session_id,r.session_repo_id,b.repository_id,s.commit_sha
        FROM work_tasks t JOIN work_task_repositories r ON r.task_id=t.id
        JOIN session_repositories b ON b.id=r.session_repo_id
        JOIN task_submissions s ON (s.task_id,s.session_repo_id)=(r.task_id,r.session_repo_id)
        WHERE t.id BETWEEN 101 AND 108 ORDER BY t.id
    """).all()
    assert rows == [(n, 1, 2, 11, 3, f"commit-{n}") for n in range(101, 109)]
