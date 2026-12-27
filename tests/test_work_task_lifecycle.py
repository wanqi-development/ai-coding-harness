"""End-to-end work target guards, local repairs and independent closure."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_coding_harness.db import dao
from ai_coding_harness.db.models import Plan, PlanCheckout, PlanRepository, Review
from ai_coding_harness.server.turn.continuation import TurnContinuation
from ai_coding_harness.server.turn.graph_runner import TurnGraphRunner
from ai_coding_harness.server.turn.task_target import WorkTarget, bind_work_target
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.review import CodeVersion, ReviewContext, build_review_tools
from tests.test_work_tasks import _database
from tests.turn_context import tool_config, turn_context


async def test_failed_lookup_pins_task_across_restore_and_new_round(tmp_path):
    async with _database(tmp_path) as (db, _):
        context = turn_context(session=db.owner)
        service = TurnGraphRunner(manager=None, approvals=None, records=None, usage=None, database=db)._binding
        failure = await service.bind_tool(context, {"target": {"task_id": 999}}, call_id="a", terms=())
        assert "BINDING_FAILED" in failure
        saved = {"runtime_state": {"work_target_binding_failed": True, "target_scope": context.target_scope.model_dump()}}
        restored = TurnContinuation(saved, None, {}).restore_context(db.owner, context.runtime, message="继续")
        args = {"target": {"document": {"session_repo_ids": [db.binding_id], "requirement": "README"}}}
        assert "TARGET_MISMATCH" in await service.bind_tool(restored, args, call_id="b", terms=())
        fresh = turn_context(session=db.owner)
        created = json.loads(await service.bind_tool(fresh, args, call_id="c", terms=()))
        assert created["task_id"] and fresh.task is None


async def _candidate(db):
    async with db.session() as sql:
        sql.add(Plan(id=84, session_id=db.owner.db_id, format_version=2, status="done", content="done"))
        await sql.flush()
        sql.add(PlanRepository(plan_id=84, session_repo_id=db.binding_id, position=1))
        sql.add(PlanCheckout(plan_id=84, session_repo_id=db.binding_id, base_ref="main", base_commit="a" * 40))
        await sql.flush()
        task = await dao.create_work_task(
            sql, session=db.owner, session_repo_id=db.binding_id, plan_id=84, title="original",
            requirement_summary="existing", base_ref="main", branch="plan",
        )
        _, submission = await dao.append_task_submission(
            sql, session=db.owner, session_repo_id=db.binding_id, task_id=task.id, plan_id=84,
            commit_sha="b" * 40, head_sha="b" * 40, base_ref="main", branch="plan",
            summary="candidate", merged_summary="done",
        )
        sql.add(Review(id=11, session_id=db.owner.db_id, plan_id=84, stage="local", status="completed",
                       base_ref="main", base_sha="a" * 40, head_ref="b" * 40, head_sha="b" * 40,
                       code_revision="e" * 64))
        return task.id, submission.id


async def test_local_repair_reuses_checkout_without_reopening_done_plan(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        task_id, submission_id = await _candidate(db)
        original = TaskContext(db.owner.db_id, db.binding_id, "/verified", plan_id=84, branch="plan", base_ref="main")
        workspace = Workspace(None, None, original)
        prepare = AsyncMock(return_value=(db.owner, workspace))
        manager = SimpleNamespace(workspaces=SimpleNamespace(prepare_plan=prepare))
        version = CodeVersion("main", "a" * 40, "plan", "b" * 40, "e" * 64, False)
        probe = AsyncMock(return_value=version)
        monkeypatch.setattr("ai_coding_harness.server.turn.local_repair.read_workspace_head", probe)
        target = WorkTarget(operation="repair", task_id=task_id, review_id=11)

        async def bind(t=target, saved=None):
            return await bind_work_target(manager, db, None, db.owner, object(), t, saved=saved)

        for changes in ({"review_id": 12}, {"task_id": task_id + 1}, {"session_repo_id": db.binding_id + 1}):
            with pytest.raises(ValueError):
                await bind(target.model_copy(update=changes))
        prepare.assert_not_called()
        _, result = await bind()
        assert result.task.task_id == task_id and result.task.review_id == 11
        assert result.task.submission_id == submission_id and result.task.plan_read_only
        assert result.task.repo_dir == "/verified" and prepare.await_args.kwargs["delivery_only"]
        saved = result.task.checkpoint()
        _, restored = await bind(saved=saved)
        assert restored.task == result.task
        _, inferred = await bind(target.model_copy(update={"review_id": None}))
        assert inferred.task.review_id == 11
        for change in ({"head_sha": "c" * 40}, {"dirty": True}, {"base_sha": "d" * 40}):
            probe.return_value = replace(version, **change)
            await bind()
            await bind(saved=saved)
        for change in ({"head_ref": "other"},):
            probe.return_value = replace(version, **change)
            with pytest.raises(ValueError):
                await bind()
            with pytest.raises(ValueError):
                await bind(saved=saved)
        probe.return_value = version
        async with db.session() as sql:
            assert (await sql.get(Plan, 84)).status == "done"
            assert (await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)).repositories[0].branch == "plan"
            (await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)).repositories[0].latest_commit_sha = "c" * 40
        _, continued = await bind()
        assert continued.task.reviewed_sha == "b" * 40


async def test_repair_reuses_plan_workspace_after_task_is_linked_to_open_pr(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        task_id, submission_id = await _candidate(db)
        async with db.session() as sql:
            pull = await dao.upsert_pull_request(
                sql, platform="gitee", owner="owner", repo="repo", number=7,
                state="open", source=dao.PR_SOURCE_AGENT, head_ref="plan",
            )
            task = await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)
            task.repositories[0].pull_request_id = pull.id
            task.status = "pr_open"

        original = TaskContext(
            db.owner.db_id, db.binding_id, "/verified", plan_id=84, branch="plan", base_ref="main",
        )
        workspace = Workspace(None, None, original)
        prepare = AsyncMock(return_value=(db.owner, workspace))
        manager = SimpleNamespace(workspaces=SimpleNamespace(prepare_plan=prepare))
        version = CodeVersion("main", "a" * 40, "plan", "b" * 40, "e" * 64, False)
        probe = AsyncMock(return_value=version)
        monkeypatch.setattr("ai_coding_harness.server.turn.local_repair.read_workspace_head", probe)
        target = WorkTarget(
            operation="repair", task_id=task_id, review_id=11,
        )

        runtime = object()
        scoped, result = await bind_work_target(
            manager, db, None, db.owner, runtime, target,
        )

        assert scoped is db.owner
        prepare.assert_awaited_once_with(
            db.owner, runtime, 84, expected_binding=db.binding_id, delivery_only=True,
        )
        assert result.task.task_id == task_id
        assert result.task.plan_id == 84
        assert result.task.pull_request_id == pull.id
        assert result.task.review_id == 11
        assert result.task.submission_id == submission_id
        assert result.task.repo_dir == "/verified"
        assert result.task.pr_number is None
        assert result.task.plan_read_only


async def test_repair_rejects_missing_checkout_and_cross_session_review(tmp_path):
    async with _database(tmp_path) as (db, _):
        task_id, _ = await _candidate(db)
        target = WorkTarget(task_id=task_id, review_id=11, operation="repair")
        for session in (replace(db.owner, db_id=999), replace(db.owner, user_id=999), db.owner):
            if session is db.owner:
                async with db.session() as sql:
                    await sql.delete(await sql.get(PlanCheckout, (84, db.binding_id)))
            with pytest.raises(ValueError):
                await bind_work_target(None, db, None, session, object(), target)


async def test_repair_preserves_uncommitted_and_new_commit_progress(tmp_path, monkeypatch):
    from ai_coding_harness.server.turn.local_repair import capture_repair_progress

    async with _database(tmp_path) as (db, _):
        task_id, _ = await _candidate(db)
        task = TaskContext(db.owner.db_id, db.binding_id, "/verified", plan_id=84, branch="plan", base_ref="main")
        workspace = Workspace(None, None, task)
        manager = SimpleNamespace(workspaces=SimpleNamespace(prepare_plan=AsyncMock(return_value=(db.owner, workspace))))
        version = CodeVersion("main", "a" * 40, "plan", "b" * 40, "e" * 64, False)
        probe = AsyncMock(return_value=version)
        monkeypatch.setattr("ai_coding_harness.server.turn.local_repair.read_workspace_head", probe)
        target = WorkTarget(task_id=task_id, review_id=11, operation="repair")
        _, bound = await bind_work_target(manager, db, None, db.owner, object(), target)
        checkpoint = bound.task.checkpoint()
        probe.return_value = replace(version, dirty=True, code_revision="f" * 64)
        await capture_repair_progress(SimpleNamespace(task=bound.task, runtime=bound), checkpoint)
        _, restored = await bind_work_target(manager, db, None, db.owner, object(), target, saved=checkpoint)
        assert restored.task == bound.task
        probe.return_value = replace(version, dirty=True, code_revision="0" * 64)
        _, continued = await bind_work_target(manager, db, None, db.owner, object(), target, saved=checkpoint)
        assert continued.task.task_id == task_id
        probe.return_value = replace(version, head_sha="c" * 40, dirty=True)
        await capture_repair_progress(SimpleNamespace(task=bound.task, runtime=bound), checkpoint)
        assert checkpoint["progress_sha"] == "c" * 40
        _, continued = await bind_work_target(manager, db, None, db.owner, object(), target, saved=checkpoint)
        assert continued.task.progress_sha == "c" * 40


@pytest.mark.parametrize("change", ["closed", "review_status", "different_remote", "ambiguous"])
async def test_repair_rejects_unavailable_or_ambiguous_candidate(tmp_path, change):
    async with _database(tmp_path) as (db, _):
        task_id, _ = await _candidate(db)
        async with db.session() as sql:
            if change == "closed":
                (await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)).status = "closed"
            elif change == "review_status":
                (await sql.get(Review, 11)).status = "running"
            elif change == "different_remote":
                await dao.upsert_pull_request(
                    sql, platform="gitee", owner="owner", repo="repo", number=7,
                    state="open", source=dao.PR_SOURCE_AGENT, head_ref="plan",
                )
            else:
                # Two independent tasks can contain the same SHA. A plan cannot own two tasks.
                (await sql.get(Review, 11)).plan_id = None
                other = await dao.create_work_task(
                    sql, session=db.owner, session_repo_id=db.binding_id,
                    title="duplicate", requirement_summary="ambiguous", branch="plan", base_ref="main",
                )
                await dao.append_task_submission(
                    sql, session=db.owner, session_repo_id=db.binding_id, task_id=other.id,
                    commit_sha="b" * 40, head_sha="b" * 40, branch="plan", base_ref="main",
                    summary="duplicate", merged_summary="duplicate",
                )
        target = WorkTarget(task_id=None if change == "ambiguous" else task_id, review_id=11,
                            operation="repair")
        if change == "ambiguous":
            from ai_coding_harness.server.turn.local_repair import _resolve

            async with db.session() as sql:
                with pytest.raises(ValueError, match="唯一任务"):
                    await _resolve(sql, db.owner, target, 11, None)
        else:
            with pytest.raises(ValueError):
                await bind_work_target(None, db, None, db.owner, object(), target)


async def test_new_clean_reviews_keep_their_submission_link(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        task_id, submission_id = await _candidate(db)
        task = TaskContext(db.owner.db_id, db.binding_id, "/verified", task_id=task_id, plan_id=84)
        context = turn_context(task=task, session=db.owner)
        version = CodeVersion("main", "a" * 40, "plan", "b" * 40, "e" * 64, False)
        monkeypatch.setattr("ai_coding_harness.tools.review.current_code_version", AsyncMock(return_value=version))
        save = next(t for t in build_review_tools(ReviewContext(
            db, db.owner.db_id, "gitee", "owner", "repo", "/verified", None, plan_id=84,
        )) if t.name == "save_review")
        for _ in range(2):
            await save.ainvoke({"report_markdown": "review", "findings": []}, config=tool_config(context))
            async with db.session() as sql:
                assert (await sql.get(Review, context.pr.review_id)).submission_id == submission_id


async def test_repair_accepts_executing_plan_and_local_progress_without_push(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        task_id, _ = await _candidate(db)
        async with db.session() as sql:
            (await sql.get(Plan, 84)).status = "executing"
            await dao.append_task_submission(
                sql, session=db.owner, session_repo_id=db.binding_id, task_id=task_id, plan_id=84,
                commit_sha="c" * 40, head_sha="", base_ref="main", branch="plan",
                summary="fix one", merged_summary="fix one",
            )
        workspace = Workspace(None, None, TaskContext(
            db.owner.db_id, db.binding_id, "/verified", task_id=task_id, plan_id=84,
            branch="plan", base_ref="main",
        ))
        prepare = AsyncMock(return_value=(db.owner, workspace))
        manager = SimpleNamespace(workspaces=SimpleNamespace(prepare_plan=prepare))
        monkeypatch.setattr("ai_coding_harness.server.turn.local_repair.read_workspace_head", AsyncMock(
            return_value=CodeVersion("main", "d" * 40, "plan", "c" * 40, "f" * 64, True),
        ))
        target = WorkTarget(task_id=task_id, review_id=11, operation="repair")
        _, bound = await bind_work_target(manager, db, None, db.owner, object(), target)
        assert bound.task.reviewed_sha == "b" * 40
        assert bound.task.progress_sha == "c" * 40
        async with db.session() as sql:
            assert (await sql.get(Plan, 84)).status == "executing"
            assert (await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)).repositories[0].latest_head_sha == "b" * 40


async def test_pr_review_without_plan_or_submission_reuses_pr_task_checkout(tmp_path, monkeypatch):
    async with _database(tmp_path) as (db, _):
        async with db.session() as sql:
            pull = await dao.upsert_pull_request(
                sql, platform="gitee", owner="owner", repo="repo", number=7,
                state="open", source=dao.PR_SOURCE_EXTERNAL, head_ref="feature/existing",
            )
            task = await dao.create_work_task(
                sql, session=db.owner, session_repo_id=db.binding_id, title="PR task",
                requirement_summary="repair", branch="feature/existing", base_ref="main",
                pull_request_id=pull.id, status="pr_open",
            )
            review = Review(session_id=db.owner.db_id, pull_request_id=pull.id, stage="pr", status="completed",
                            base_ref="main", base_sha="a" * 40, head_ref="feature/existing",
                            head_sha="b" * 40, code_revision="e" * 64)
            sql.add(review)
            await sql.flush()
            task_id, review_id = task.id, review.id
        workspace = Workspace(None, None, TaskContext(
            db.owner.db_id, db.binding_id, "/pulls/pr-7", branch="feature/existing", base_ref="main",
        ))
        prepare = AsyncMock(return_value=(db.owner, workspace))
        manager = SimpleNamespace(workspaces=SimpleNamespace(prepare_pull=prepare))
        monkeypatch.setattr("ai_coding_harness.server.turn.local_repair.read_workspace_head", AsyncMock(
            return_value=CodeVersion("main", "a" * 40, "feature/existing", "c" * 40, "f" * 64, True),
        ))
        target = WorkTarget(task_id=task_id, review_id=review_id, operation="repair")
        _, bound = await bind_work_target(manager, db, None, db.owner, object(), target)
        assert bound.task.task_id == task_id and bound.task.plan_id is None
        assert bound.task.pr_number == 7 and bound.task.repo_dir == "/pulls/pr-7"
        assert bound.task.reviewed_sha == "b" * 40 and bound.task.progress_sha == "c" * 40
        prepare.assert_awaited_once()


async def test_alternative_identifiers_must_resolve_the_same_persisted_task(tmp_path):
    from ai_coding_harness.agent.target_scope import BindingError, TargetScope, select_target

    async with _database(tmp_path) as (db, _):
        task_id, _ = await _candidate(db)
        scope = TargetScope(task_id=task_id, session_repo_id=db.binding_id)
        await select_target(db, db.owner, scope, plan_id=84, operation="verify")
        assert scope.task_id == task_id and scope.plan_id is None
        async with db.session() as sql:
            pull = await dao.upsert_pull_request(
                sql, platform="gitee", owner="owner", repo="repo", number=7,
                state="open", source=dao.PR_SOURCE_AGENT, head_ref="plan",
            )
            (await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)).repositories[0].pull_request_id = pull.id
        await select_target(db, db.owner, scope, pr_number=7, operation="deliver")
        assert scope.task_id == task_id
        with pytest.raises(BindingError):
            await select_target(db, db.owner, scope, plan_id=85)
        assert scope.task_id == task_id


async def test_resolved_pr_alias_keeps_the_plan_tasks_original_workspace(tmp_path, monkeypatch):
    from ai_coding_harness.agent.target_scope import TargetScope

    async with _database(tmp_path) as (db, _):
        task_id, _ = await _candidate(db)
        async with db.session() as sql:
            pull = await dao.upsert_pull_request(
                sql, platform="gitee", owner="owner", repo="repo", number=7,
                state="open", source=dao.PR_SOURCE_AGENT, head_ref="plan",
            )
            (await dao.get_task_by_id(sql, session=db.owner, task_id=task_id)).repositories[0].pull_request_id = pull.id
        context = turn_context(session=db.owner)
        context.target_scope = TargetScope(task_id=task_id, session_repo_id=db.binding_id)
        tracker = SimpleNamespace(lookup=AsyncMock(return_value=({}, pull)))
        manager = SimpleNamespace(workspaces=SimpleNamespace(pull_tracker=lambda session: tracker))
        service = TurnGraphRunner(manager=manager, approvals=None, records=None, usage=None, database=db)._binding
        result = await service.bind_tool(context, {"target": {"session_repo_id": db.binding_id, "pr_number": 7}},
                                         call_id="alias", terms=())
        assert json.loads(result)["task_id"] == task_id
        assert context.target_scope.task_id == task_id and context.target_scope.pr_number is None


async def test_local_submission_receipt_and_push_are_independent_and_idempotent(tmp_path):
    async with _database(tmp_path) as (db, _):
        task_id, _ = await _candidate(db)
        task = TaskContext(db.owner.db_id, db.binding_id, "/verified", task_id=task_id,
                           plan_id=84, branch="plan", base_ref="main")
        ctx = turn_context(task=task, session=db.owner)
        from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools

        record = next(t for t in build_work_task_tools(WorkTaskContext(db, db.owner)) if t.name == "recordTaskSubmission")
        args = {"task_id": task_id, "commit_sha": "c" * 40, "branch": "plan", "base_ref": "main",
                "summary": "fix one", "merged_summary": "all fixes"}
        local = json.loads(await record.ainvoke(args, config=tool_config(ctx)))
        assert local["latest_commit_sha"] == "c" * 40 and local["latest_head_sha"] == "b" * 40
        pushed = json.loads(await record.ainvoke({**args, "head_sha": "c" * 40}, config=tool_config(ctx)))
        assert len(pushed["submissions"]) == 2 and pushed["latest_head_sha"] == "c" * 40
        repeated = json.loads(await record.ainvoke(args, config=tool_config(ctx)))
        assert repeated["latest_head_sha"] == "c" * 40
        # A delayed receipt for the previous commit cannot move the candidate backwards.
        old = json.loads(await record.ainvoke({**args, "commit_sha": "b" * 40}, config=tool_config(ctx)))
        assert old["latest_commit_sha"] == "c" * 40 and old["latest_head_sha"] == "c" * 40
