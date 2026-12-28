"""QA must never open or prepare an execution task to inspect its files."""

import json
from datetime import UTC, datetime

from ai_coding_harness.config import Settings
from ai_coding_harness.db import dao
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.test_work_tasks import _database


async def create_task(db, status, *, prepared=True, base="a" * 40):
    async with db.session() as sql:
        task = await dao.create_work_task(
            sql, session=db.owner, session_repo_id=db.binding_id, title=status, requirement_summary=status,
        )
        if status != "active":
            task.status, task.finished_at = status, datetime.now(UTC)
        row = await dao.get_task_repository(sql, session=db.owner, task_id=task.id, session_repo_id=db.binding_id)
        if prepared:
            row.prepared, row.base_ref, row.base_commit = True, "main", base
            row.branch = f"harness/task-{task.id}-repo-{row.identity.id}"
        return task.id


async def test_qa_candidates_include_finished_without_changing_coding(tmp_path):
    async with _database(tmp_path) as (db, _):
        for status in ("closed", "merged", "active"):
            await create_task(db, status, prepared=status != "active")

        async def query(qa):
            ctx = WorkTaskContext(db, db.owner, settings=Settings(_env_file=None), qa_read_only=qa)
            tool = next(t for t in build_work_task_tools(ctx) if t.name == "getWorkTask")
            return json.loads(await tool.ainvoke({}))

        assert [t["status"] for t in await query(False)] == ["active"]
        tasks = await query(True)
        assert {t["status"] for t in tasks} == {"active", "merged", "closed"}
        for task in tasks:
            row, = task["repositories"]
            assert row["worktree"] == (
                f"/ai_coding/project/tasks/{task['task_id']}/{row['repository_id']}" if row["prepared"] else None
            )
        db.owner.repositories.clear()
        assert await query(True) == []
