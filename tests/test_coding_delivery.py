"""Coding delivery policy, versioned review and the PR side-effect boundary."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.runnables.config import var_child_runnable_config
from langgraph.store.memory import InMemoryStore

from ai_coding_harness.agent.graph import build_agent
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.config import Settings
from ai_coding_harness.core.delivery_policy import (
    DeliveryRequest,
    matching_preference,
    parse_delivery_preference,
    parse_delivery_request,
    read_delivery_preferences,
    save_delivery_preference,
)
from ai_coding_harness.db import dao
from ai_coding_harness.db.models import TaskSubmissionDelivery
from ai_coding_harness.tools import git as git_mod
from ai_coding_harness.tools import review as review_mod
from ai_coding_harness.tools.delivery import (
    DeliveryCandidate,
    DeliveryContext,
    DeliveryTurn,
    GitCandidate,
    authorization_source,
    record_acceptance,
    summarize_diff,
)
from ai_coding_harness.tools.git import GiteeRepo, build_pr_tools
from ai_coding_harness.tools.review import CodeVersion, ReviewContext, build_review_tools
from ai_coding_harness.tools.work_task import WorkTaskContext, build_work_task_tools
from tests.agent_middleware import graph_middleware
from tests.test_loop_guard import _ToolScript
from tests.test_reviews import TASK_SCOPE, _database
from tests.test_turn_context_middleware import _Recorder

BASE = "1" * 40
HEAD = "2" * 40


def _change(path: str) -> str:
    return f":100644 100644 {'a' * 40} {'b' * 40} M\0{path}\0"


@pytest.mark.parametrize("message", [
    "改一下这个问题", "如何创建 PR", "要不要创建 PR？", "等我验收后再创建 PR",
    "举例说「改完直接提 PR」", "请告诉我直接提 PR 的步骤",
])
def test_default_and_discussion_never_authorize_creation(message):
    assert parse_delivery_request(message).create_pr is not True


def test_explicit_delivery_commands_are_independent():
    assert parse_delivery_request("改完直接提 PR").after_changes
    accepted = parse_delivery_request("验收通过，创建 PR")
    assert accepted.create_pr and accepted.accept and accepted.candidate_only
    assert parse_delivery_request("验收通过并创建PR吧") == accepted
    skipped = parse_delivery_request("先改代码，不审查")
    assert skipped.require_review is False and skipped.create_pr is None
    assert parse_delivery_request("改完直接提 PR，这次别提 PR").create_pr is False


async def test_delivery_preferences_are_explicit_scoped_and_visible_to_markdown():
    store = InMemoryStore()
    repo = "gitee/owner/repo"
    auto = parse_delivery_preference("以后这个仓库的纯文档改动完成后自动创建 PR", repo)
    skip = parse_delivery_preference("以后这个仓库的代码改动默认跳过审查", repo)
    assert auto is not None and skip is not None
    await save_delivery_preference(store, 1, auto)
    await save_delivery_preference(store, 1, skip)
    rules = await read_delivery_preferences(store, 1, repo)
    assert matching_preference(rules, "create_pr", "docs").enabled is True
    assert matching_preference(rules, "create_pr", "code") is None
    assert matching_preference(rules, "review", "code").enabled is False
    assert await read_delivery_preferences(store, 2, repo) == ()
    assert await read_delivery_preferences(store, 1, "gitee/owner/other") == ()
    item = await store.aget(("preferences", "1"), auto.key)
    assert item.value["content"] == auto.content


def test_code_digest_survives_adding_documentation():
    source = summarize_diff(BASE, _change("app.py"))
    mixed = summarize_diff(BASE, _change("app.py") + _change("docs/example.md"))
    docs = summarize_diff(BASE, _change("README.md"))
    assert source.kind == mixed.kind == "code"
    assert source.code_digest == mixed.code_digest
    assert docs.kind == "docs"


def test_explicit_permission_is_pinned_and_overrides_preferences():
    saved = parse_delivery_preference(
        "以后这个仓库的纯文档改动完成后自动创建 PR", "gitee/owner/repo",
    )
    assert saved is not None
    direct = DeliveryTurn(parse_delivery_request("创建 PR"), (saved,), 7, HEAD)
    assert authorization_source(direct, "docs", 7, 13, HEAD) == "user"
    assert not authorization_source(direct, "docs", 7, 14, BASE)
    assert not authorization_source(direct, "docs", 8, 13, HEAD)
    preferred = DeliveryTurn(DeliveryRequest(), (saved,), 7, HEAD, submitted_id=14)
    assert authorization_source(preferred, "docs", 7, 14, HEAD) == "preference"
    assert not authorization_source(preferred, "code", 7, 14, HEAD)
    assert not authorization_source(preferred, "docs", 7, 13, HEAD)
    preferred.request = parse_delivery_request("改完给我看，先别提 PR")
    assert not authorization_source(preferred, "docs", 7, 14, HEAD)


async def test_pending_review_does_not_generate_tool_calls_for_the_model():
    state = TurnState()
    state.delivery = DeliveryTurn(DeliveryRequest(), (), 7, "")
    state.delivery.candidate = DeliveryCandidate(
        12, 7, HEAD, "feature/test", "main",
        GitCandidate(BASE, "a" * 64, "code"), None, True, "",
    )
    model, reviewer = _Recorder(), _Recorder()
    agent = build_agent(
        model=model, backend=None, tools=[], store=None, checkpointer=None,
        system_prompt="Coding", middleware=graph_middleware("main", model),
        subagents=[{"name": "reviewer", "description": "Review code", "system_prompt": "Review",
                    "model": reviewer, "tools": []}],
    )
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": "审查已登记的候选"}]},
        config={"configurable": {"turn_state": state}},
    )
    assert len(model.seen) == 1
    assert not reviewer.seen
    assert not any(message.type == "tool" for message in result["messages"])
    assert state.delivery.candidate.needs_review


@pytest.mark.parametrize("new_workspace", [False, True])
async def test_pr_waits_for_review_and_current_version_authorization(
    tmp_path: Path, monkeypatch, new_workspace: bool,
):
    local = True

    async def execute(command, *, timeout):
        if not local and "git -C /ai_coding/project/repo" in command:
            return SimpleNamespace(exit_code=1, output="")
        if "git init --quiet --bare" in command:
            return SimpleNamespace(exit_code=0, output="")
        if "rev-parse" in command or "merge-base" in command:
            output = BASE
        elif "ls-remote" in command:
            output = f"{HEAD}\trefs/heads/feature/example"
        else:
            assert "diff --raw" in command
            output = _change("app.py")
        return SimpleNamespace(exit_code=0, output=output)

    backend = SimpleNamespace(aexecute=AsyncMock(side_effect=execute))
    platform = SimpleNamespace(
        find_open_pull=AsyncMock(return_value=None),
        create_pr=AsyncMock(return_value={
            "number": 7, "state": "open", "html_url": "https://gitee.com/owner/repo/pulls/7",
            "head": {"ref": "feature/example", "sha": HEAD}, "base": {"ref": "main"},
        }),
    )
    monkeypatch.setattr(git_mod, "build_git_client", lambda *_: platform)
    async with _database(tmp_path) as (db, session_id):
        async with db.session() as sql:
            task = await dao.create_work_task(
                sql, scope=TASK_SCOPE, title="Update code", requirement_summary="Change app",
            )
        workspace = DeliveryContext(
            db, TASK_SCOPE, backend, "/ai_coding/project/repo", "https://gitee.com/owner/repo.git",
        )
        ctx = WorkTaskContext(db, TASK_SCOPE, workspace)
        task_tools = {tool.name: tool for tool in build_work_task_tools(ctx)}
        pr = next(tool for tool in build_pr_tools(
            Settings(), GiteeRepo(owner="owner", repo="repo"),
            database=db, session_id=session_id, work_task_ctx=ctx,
        ) if tool.name == "create_pr")
        state = TurnState()
        state.delivery = DeliveryTurn(DeliveryRequest(), (), task.id, "")
        token = var_child_runnable_config.set({"configurable": {"turn_state": state}})
        try:
            args = {"task_id": task.id, "title": "Update code", "body": "Details"}
            receipt = await task_tools["recordTaskSubmission"].ainvoke({
                "task_id": task.id, "commit_sha": HEAD, "head_sha": HEAD,
                "branch": "feature/example", "base_ref": "main",
                "summary": "Updated", "merged_summary": "Updated",
                "changed_files": ["README.md"],
            })
            recorded = json.loads(receipt)["delivery"]
            assert recorded["review_required"] is True
            submission_id = state.delivery.candidate.submission_id
            assert recorded["review_target"] == {
                "submission_id": submission_id, "base_sha": BASE, "head_sha": HEAD, "review_dir": "",
            }
            assert "待验收" in await pr.ainvoke(args)
            assert not platform.find_open_pull.called

            state.delivery = DeliveryTurn(parse_delivery_request("验收通过，创建 PR"), (), task.id, HEAD)
            local = not new_workspace
            blocked = await pr.ainvoke(args)
            assert "先完成审查" in blocked
            target = json.loads(blocked.split("review_target: ", 1)[1])
            assert target == {**recorded["review_target"], "review_dir": state.delivery.candidate.review_dir}
            assert bool(target["review_dir"]) == new_workspace
            assert not platform.create_pr.called
            save = next(tool for tool in build_review_tools(ReviewContext(
                db, session_id, "gitee", "owner", "repo", workspace.repo_dir, backend,
            )) if tool.name == "save_review")
            report = {"report_markdown": "# Review", "findings": []}
            assert "与本轮候选版本不一致" in await save.ainvoke({
                **report, "submission_id": submission_id + 1,
            })
            assert "仅适用于本地候选" in await save.ainvoke({
                **report, "submission_id": submission_id, "stage": "pr",
            })
            version = AsyncMock(return_value=CodeVersion("main", BASE, "main", BASE, "a" * 64, False))
            monkeypatch.setattr(review_mod, "current_code_version", version)
            assert "审查已保存" in await save.ainvoke(report)
            version.assert_awaited_once()
            assert state.delivery.candidate.needs_review
            async with db.session() as sql:
                row = await sql.get(TaskSubmissionDelivery, submission_id)
                assert row.review_id is None
                row.base_sha = HEAD
            assert "待审查候选版本已变化" in await save.ainvoke({
                **report, "submission_id": submission_id,
            })
            async with db.session() as sql:
                row = await sql.get(TaskSubmissionDelivery, submission_id)
                assert row.review_id is None
                row.base_sha = BASE

            model = _ToolScript(script=[
                {"name": "write_todos", "args": {
                    "todos": [{"content": "Review candidate", "status": "in_progress"}],
                }},
                {"name": "task", "args": {"subagent_type": "reviewer", "description": json.dumps(target)}},
            ])
            reviewer = _ToolScript(script=[{
                "name": "save_review", "args": {**report, "submission_id": submission_id},
            }])
            agent = build_agent(
                model=model, backend=None, tools=[], store=None, checkpointer=None,
                system_prompt="Coding", middleware=graph_middleware("main", model),
                subagents=build_subagents(
                    tools_by_role={"reviewer": [save]}, model_for=lambda _: reviewer,
                    middleware_for=graph_middleware,
                ),
            )
            await agent.ainvoke(
                {"messages": [{"role": "user", "content": blocked}]},
                config={"configurable": {"turn_state": state}},
            )
            assert any(HEAD in message.text for message in reviewer.seen[0])
            assert not state.delivery.candidate.needs_review
            assert state.review_payload["head_sha"] == HEAD
            assert state.review_payload["base_sha"] == BASE

            state.delivery = DeliveryTurn(parse_delivery_request("验收通过，创建 PR"), (), task.id, HEAD)
            await record_acceptance(db, TASK_SCOPE, task.id, state.delivery.request, HEAD)
            assert "已创建" in await pr.ainvoke(args)
            platform.create_pr.assert_awaited_once()
            async with db.session() as sql:
                row = await sql.get(TaskSubmissionDelivery, submission_id)
                assert row.review_id and row.accepted_by == TASK_SCOPE.user_id
                assert row.pr_authorization == "user"
        finally:
            var_child_runnable_config.reset(token)
