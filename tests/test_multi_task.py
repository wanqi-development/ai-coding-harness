"""Repository boundaries and aggregate delivery of a single task."""

from datetime import UTC, datetime

from ai_coding_harness.db import dao
from ai_coding_harness.db.dao.pull_requests import upsert_pull_request
from ai_coding_harness.db.models import WorkTask
from tests.test_reviews import _database, add_binding, list_bindings, repository_index


async def test_two_repositories_same_sha_and_independent_delivery(tmp_path):
    async with _database(tmp_path) as (database, sid):
        session = database.owner
        async with database.session() as db:
            await add_binding(db, session_id=sid, platform="gitee", owner="owner", name="other",
                              url="https://gitee.com/owner/other")
            session.repositories = repository_index(await list_bindings(db, sid))
            ids = list(session.repositories)
            task = await dao.create_work_task(
                db, session=session, session_repo_id=ids[0], repository_ids=ids,
                title="docs", requirement_summary="update both",
            )
            task_id = task.id
            for key, binding in session.repositories.items():
                await dao.append_task_submission(
                    db, session=session, session_repo_id=key, task_id=task_id, branch=f"feature/{key}",
                    base_ref="main", commit_sha="a" * 40, head_sha="a" * 40, summary="docs",
                )
                pull = await upsert_pull_request(db, platform="gitee", owner="owner", repo=binding.name,
                                                 number=5, state="open", source="agent",
                                                 remote_updated_at=datetime(2026, 1, 1, tzinfo=UTC))
                await dao.link_work_task_pull(
                    db, session=session, session_repo_id=key, task_id=task_id, pull_request_id=pull.id,
                )
            assert task.current_summary == "update both"
            assert {r.session_repo_id for r in task.repositories} == set(ids)
            matched, = await dao.list_work_tasks(db, session=session, session_repo_id=ids[0], pr_number=5)
            assert matched.id == task_id
            payload = dao.work_task_payload(matched, await dao.submissions_for(db, task_id))
            assert {r["session_repo_id"] for r in payload["repositories"]} == set(ids)
            for row in payload["repositories"]:
                submission, = row["submissions"]
                assert submission["branch"] == f"feature/{row['session_repo_id']}"
                assert row["pr_state"] == "open"
            assert len(await dao.submissions_for(db, task_id)) == 2
            assert len(await dao.submissions_for(db, task_id, ids[0])) == 1
        for key in ids:
            async with database.session() as db:
                await upsert_pull_request(db, platform="gitee", owner="owner", repo=session.repositories[key].name,
                                          number=5, state="merged", remote_updated_at=datetime(2026, 1, 2, tzinfo=UTC))
                row = await db.get(WorkTask, task_id)
                assert row.status == ("merged" if key == ids[-1] else "active")


async def test_task_scope_and_repository_identity(tmp_path):
    async with _database(tmp_path) as (database, sid):
        session = database.owner
        async with database.session() as db:
            await add_binding(db, session_id=sid, platform="gitee", owner="owner", name="other",
                              url="https://gitee.com/owner/other")
            session.repositories = repository_index(await list_bindings(db, sid))
            ids = list(session.repositories)
            parent = await dao.create_work_task(
                db, session=session, session_repo_id=ids[0], repository_ids=ids,
                title="docs", requirement_summary="both",
            )
            assert isinstance(parent, WorkTask)
            task_id = parent.id
        async with database.session() as db:
            task = await dao.get_task_by_id(db, session=session, task_id=task_id)
            assert {r.session_repo_id for r in task.repositories} == set(ids)
            for key in ids:
                row = await dao.get_task_repository(db, session=session, task_id=task_id, session_repo_id=key)
                assert row.task is task
                assert row.identity.name_key == session.repositories[key].name
                assert not hasattr(row, "status") and not hasattr(row, "id")
            assert await dao.get_task_repository(db, session=session, task_id=task_id, session_repo_id=-1) is None
            updated = await dao.update_work_task(db, session=session, task_id=task_id, title="updated")
            assert updated is task and updated.title == "updated"
            closed = await dao.close_work_task(db, session=session, task_id=task_id)
            assert closed is task
            payload = dao.work_task_payload(closed, [])
            assert {r["session_repo_id"] for r in payload["repositories"]} == set(ids)
            assert "branch" not in payload and "source" not in payload
