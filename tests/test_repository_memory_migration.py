"""Exercise both directions against the real schema and historical PR snapshots."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from tests.postgres_database import postgres_url


def test_claim_expiry_preserves_legacy_writer_on_upgrade_and_rollback():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    revision = scripts.get_revision("c847d3e2a651")
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            for step in reversed(list(scripts.walk_revisions(head=revision.down_revision))):
                step.module.upgrade()
            q = db.exec_driver_sql
            q("INSERT INTO repository_identities(id,platform,owner_key,name_key) VALUES (3,'github','team','demo')")
            q("""INSERT INTO repository_memory_states(repository_id,base_ref,version,status)
                 VALUES (3,'main',7,'initializing')""")
            query = "SELECT version,status,updated_at FROM repository_memory_states"
            old = q(query).one()
            revision.module.upgrade()
            assert q("SELECT claim_expires_at FROM repository_memory_states").scalar_one() is None
            q("UPDATE repository_memory_states SET claim_expires_at=now()")
            assert q("SELECT claim_expires_at FROM repository_memory_states").scalar_one().tzinfo
            revision.module.downgrade()
            assert "claim_expires_at" not in set(q("SELECT * FROM repository_memory_states").keys())
            assert q(query).one() == old
    finally:
        engine.dispose()


def test_upgrade_existing_pulls_and_rollback():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    revision = scripts.get_revision("da7b4e028c36")
    engine = sa.create_engine(postgres_url())
    try:
        with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
            for step in reversed(list(scripts.walk_revisions(head=revision.down_revision))):
                step.module.upgrade()
            q = db.exec_driver_sql
            q("""
                INSERT INTO users(id, username) VALUES (1,'owner');
                INSERT INTO sessions(id,user_id,public_id,workspace_id)
                    VALUES (1,1,gen_random_uuid(),gen_random_uuid());
                INSERT INTO repository_identities(id,platform,owner_key,name_key)
                    VALUES (3,'github','team','demo');
                INSERT INTO session_repositories(id,session_id,repository_id,url)
                    VALUES (7,1,3,'https://github.com/team/demo');
                INSERT INTO pull_requests(id,platform,repo_owner,repo_name,number,state,source,synced_head_sha)
                    VALUES (11,'github','Team','Demo',1,'merged','agent','old'),
                           (12,'github','Team','Demo',2,'open','unknown',NULL),
                           (13,'github','Team','Demo',3,'closed','external',NULL),
                           (14,'github','Team','Demo',4,'merged','external',NULL);
                INSERT INTO work_tasks(id,user_id,session_id,status,finished_at,requirement_summary)
                    VALUES(15,1,1,'merged',now(),'old task');
                INSERT INTO work_task_repositories(task_id,session_repo_id,pull_request_id)
                    VALUES(15,7,11);
                INSERT INTO task_submissions(task_id,session_repo_id,commit_sha,head_sha,branch,summary)
                    VALUES(15,7,'old','old','dev','history');
            """)
            tables = ("pull_requests", "work_tasks", "work_task_repositories", "task_submissions")

            def snapshot():
                return [q(f"SELECT * FROM {table} ORDER BY 1").all() for table in tables]

            original = snapshot()
            revision.module.upgrade()
            assert q("SELECT count(*) FROM repository_memory_states").scalar_one() == 0
            assert q("""SELECT memory_status, memory_synced_at, merged_at, merge_commit_sha
                        FROM pull_requests ORDER BY id""").all() == [
                (value, None, None, None) for value in ("pending", None, None, "pending")
            ]
            assert snapshot()[1:] == original[1:]
            for statement in (
                "UPDATE pull_requests SET memory_status='completed' WHERE id=11",
                "UPDATE pull_requests SET memory_status='pending' WHERE id=12",
                "UPDATE pull_requests SET memory_synced_at=now() WHERE id=14",
                "INSERT INTO repository_memory_states(repository_id,base_ref,status) VALUES(3,'main','ready')",
                "INSERT INTO repository_memory_states(repository_id,base_ref) VALUES(3,'  ')",
                "INSERT INTO repository_memory_states(repository_id,base_ref,version) VALUES(3,'main',-1)",
                "INSERT INTO repository_memory_states(repository_id,base_ref) VALUES(4,'main')",
                """INSERT INTO repository_memory_states
                   (repository_id,base_ref,status,commit_sha,initialized_at,refreshed_at)
                   VALUES(3,'main','ready','bad',now(),now())""",
            ):
                with pytest.raises(sa.exc.IntegrityError), db.begin_nested():
                    q(statement)
            q("""INSERT INTO repository_memory_states
                    (repository_id,base_ref,status,commit_sha,initialized_at,refreshed_at,pr_scanned_until)
                    VALUES(3,'main','ready',repeat('a',40),now(),now(),now());
                 UPDATE pull_requests SET memory_status='completed',memory_synced_at=now() WHERE id=11""")
            head = scripts.get_revision("ea1f57bd6924")
            assert head.down_revision == revision.revision
            q("UPDATE pull_requests SET merged_at=now(), merge_commit_sha=repeat('b',40) WHERE id=11")
            query = """SELECT source, synced_head_sha, merged_at, merge_commit_sha FROM pull_requests WHERE id=11"""
            metadata = "SELECT commit_sha, base_ref, version, status, refreshed_at FROM repository_memory_states"
            prior = q(query).one(), q(metadata).one()
            head.module.upgrade()
            for table, fields in (("pull_requests", {"memory_status", "memory_synced_at"}),
                                  ("repository_memory_states", {"pr_scanned_until"})):
                assert not fields.intersection(q(f"SELECT * FROM {table} LIMIT 0").keys())
            assert (q(query).one(), q(metadata).one()) == prior
            assert snapshot()[1:] == original[1:]
            head.module.downgrade()
            assert q("SELECT memory_status, memory_synced_at FROM pull_requests WHERE id=11").one() == (None, None)
            assert q("SELECT pr_scanned_until FROM repository_memory_states").scalar_one() is None
            head.module.upgrade()
            assert (q(query).one(), q(metadata).one()) == prior
            head.module.downgrade()
            revision.module.downgrade()
            assert snapshot() == original
            revision.module.upgrade()
            assert q("SELECT synced_head_sha,memory_status FROM pull_requests WHERE id=11").one() == (
                "old", "pending",
            )
    finally:
        engine.dispose()
