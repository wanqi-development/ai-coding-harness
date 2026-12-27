"""Repository boundaries and aggregate delivery of a single task."""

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
                    base_ref="main", commit_sha="a" * 40, head_sha="a" * 40, summary="docs", merged_summary="docs",
                )
                pull = await upsert_pull_request(db, platform="gitee", owner="owner", repo=binding.name,
                                                 number=5, state="open", source="agent")
                await dao.link_work_task_pull(
                    db, session=session, session_repo_id=key, task_id=task_id, pull_request_id=pull.id,
                )
            assert len(await dao.submissions_for(db, task_id)) == 2
            assert len(await dao.submissions_for(db, task_id, ids[0])) == 1
        for key in ids:
            async with database.session() as db:
                await upsert_pull_request(db, platform="gitee", owner="owner", repo=session.repositories[key].name,
                                          number=5, state="merged")
                row = await db.get(WorkTask, task_id)
                assert row.status == ("merged" if key == ids[-1] else "pr_open")
