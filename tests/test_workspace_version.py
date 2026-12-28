"""Upgrade an isolated schema, preserving prepared checkouts only."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from tests.postgres_database import postgres_url


def test_workspace_version_upgrade_and_rollback():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    revision = scripts.get_revision("b76de94ac102")
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            for step in reversed(list(scripts.walk_revisions(head=revision.down_revision))):
                step.module.upgrade()
            q = db.exec_driver_sql
            q("""
                INSERT INTO users(id,username) VALUES (1,'owner');
                INSERT INTO sessions(id,user_id,public_id,workspace_id)
                    VALUES (1,1,gen_random_uuid(),gen_random_uuid());
                INSERT INTO repository_identities(id,platform,owner_key,name_key)
                    VALUES (3,'github','team','demo');
                INSERT INTO session_repositories(id,session_id,repository_id,url)
                    VALUES (7,1,3,'https://github.com/team/demo');
                INSERT INTO work_tasks(id,user_id,session_id,status,requirement_summary)
                    VALUES (1,1,1,'active','old'), (2,1,1,'active','ready'), (3,1,1,'active','new');
                INSERT INTO work_task_repositories(task_id,session_repo_id,prepared,branch,base_ref,base_commit)
                    VALUES (1,7,false,'','',''), (2,7,true,'harness/task-2-repo-3','main',repeat('a',40));
            """)
            revision.module.upgrade()
            q("INSERT INTO work_task_repositories(task_id,session_repo_id) VALUES (3,7)")
            assert q("SELECT task_id,workspace_version,prepared FROM work_task_repositories ORDER BY 1").all() == [
                (1, 0, False), (2, 1, True), (3, 1, False),
            ]
            revision.module.downgrade()
            assert "workspace_version" not in {c["name"] for c in sa.inspect(db).get_columns("work_task_repositories")}
            assert q("SELECT count(*) FROM work_task_repositories").scalar_one() == 3
    finally:
        engine.dispose()


@pytest.mark.parametrize("version,branch", [(0, ""), (1, "harness/plan-4-repo-3")])
def test_reject_old_version_or_old_plan_branch_before_git(version, branch):
    from ai_coding_harness.session.workspace import check_workspace_version

    row = SimpleNamespace(workspace_version=version, branch=branch, task_id=5)
    with pytest.raises(ValueError, match="历史"):
        check_workspace_version(row, 3)
