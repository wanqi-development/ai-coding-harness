"""方案查询、关闭、角色工具注册及交付关联测试。"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from langchain_core.runnables.config import var_child_runnable_config

from ai_coding_harness.config import Settings
from ai_coding_harness.session.context import Session
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.tools import git as git_mod
from ai_coding_harness.tools import plan as plan_mod
from ai_coding_harness.tools.git import GiteeRepo, build_pr_tools
from ai_coding_harness.tools.plan import build_plan_tools
from ai_coding_harness.tools.register import build_subagent_tools
from tests.session_factory import single_repo_session
from tests.turn_context import tool_config, turn_context


def _session() -> Session:
    repo = GiteeRepo(owner="owner", repo="repo")
    return single_repo_session(public_id="s", db_id=1, repo=repo)


def _plan(**over) -> SimpleNamespace:
    base = {"id": 7, "status": "pending", "title": None, "content": "正文", "steps": None}
    base.update(over)
    return SimpleNamespace(**base)


class _Db:
    @asynccontextmanager
    async def session(self):
        yield None


@pytest.mark.parametrize("status", ["pending", "failed", "closed", "done", None])
async def test_reference_queries_status_without_loading_the_document(monkeypatch, status):
    seen = {}

    async def reference(db, *, session_id, plan_id):
        seen.update(session_id=session_id, plan_id=plan_id)
        return {"plan_id": plan_id, "title": "Plan", "status": status} if status else None

    async def no_full_read(*args, **kwargs):
        pytest.fail("reference must not load the full plan")

    monkeypatch.setattr(plan_mod.dao, "get_plan_reference", reference)
    monkeypatch.setattr(plan_mod.dao, "get_plan", no_full_read)
    tool = next(t for t in build_plan_tools(_Db(), _session(), Settings(_env_file=None)) if t.name == "getPlanReference")
    result = json.loads(await tool.ainvoke({"plan_id": 7}))
    assert (result["status"] if result else None) == status
    assert seen == {"session_id": 1, "plan_id": 7}


@pytest.mark.parametrize("reader", ["coding", "planner"])
async def test_plan_content_scope_does_not_include_steps(monkeypatch, reader):
    async def get_plan(*args, **kwargs):
        return _plan(steps=[{"goal": "step details"}])

    monkeypatch.setattr(plan_mod.dao, "get_plan", get_plan)
    tool = next(t for t in build_plan_tools(_Db(), _session(), Settings(_env_file=None), reader=reader) if t.name == "get_plan")
    content = json.loads(await tool.ainvoke({"plan_id": 7}))
    assert "steps" not in content
    if reader == "coding":
        assert "summary" in content and "content" not in content
    else:
        assert content["content"] == "正文"
    result = await tool.ainvoke({"plan_id": 7, "key": "steps"})
    if reader == "coding":
        assert "只能查询方案概要" in result
    else:
        assert json.loads(result)["steps"] == [{"goal": "step details"}]


class TestPlanCrud:
    """查询和关闭已有方案。"""

    class _Db:
        @asynccontextmanager
        async def session(self):
            yield None

    async def _call(self, monkeypatch, name: str, *, plan=None, latest=None, **args):
        calls: list[tuple] = []

        async def fake_get_plan(db, *, session_id, plan_id):
            calls.append(("get_plan", plan_id, session_id))
            return plan

        async def fake_get_latest(db, *, session_id, include_drafts=False):
            calls.append(("get_latest", session_id))
            return latest

        async def fake_set_status(db, plan_id, status, *, session_id=None):
            calls.append(("set_status", plan_id, status, session_id))
            return True

        async def fake_delete_record(db, *, session_id, plan_id):
            calls.append(("delete_record", plan_id, session_id))
            return 1

        for attr, fn in (
            ("get_plan", fake_get_plan),
            ("get_latest_plan", fake_get_latest),
            ("set_plan_status", fake_set_status),
            ("delete_plan_record", fake_delete_record),
        ):
            monkeypatch.setattr(plan_mod.dao, attr, fn)
        tool = next(t for t in build_plan_tools(self._Db(), _session(), Settings(_env_file=None)) if t.name == name)
        return await tool.ainvoke(args), calls

    async def test_delete_requires_a_checkpointed_confirmation(self, monkeypatch):
        msg, calls = await self._call(
            monkeypatch, "deletePlan", plan=_plan(status="pending"), plan_id=7
        )

        assert "需要用户确认" in msg
        assert not [c for c in calls if c[0] in ("set_status", "delete_record")]

    async def test_deleting_twice_says_so(self, monkeypatch):
        msg, calls = await self._call(
            monkeypatch, "deletePlan", plan=_plan(status="closed"), plan_id=7
        )

        assert "之前已经删过" in msg
        assert not [c for c in calls if c[0] == "set_status"]

    async def test_a_superseded_plan_does_not_need_deletion(self, monkeypatch):
        msg, calls = await self._call(
            monkeypatch, "deletePlan", plan=_plan(status="superseded"), plan_id=7
        )

        assert "已被新方案替代" in msg
        assert not [c for c in calls if c[0] in ("set_status", "delete_record")]

    async def test_a_missing_plan_reports_not_found(self, monkeypatch):
        msg, _ = await self._call(monkeypatch, "deletePlan", plan=None, plan_id=7)

        assert "未找到方案 7" in msg

    async def test_get_plan_defaults_to_the_latest(self, monkeypatch):
        msg, calls = await self._call(monkeypatch, "get_plan", latest=_plan(content="最新正文"))

        assert "最新正文" in msg
        assert calls == [("get_latest", 1)]

    async def test_get_plan_by_id_can_read_a_deleted_one(self, monkeypatch):
        """软删之后记录还在：按 id 仍读得到（状态里看得见 closed）。"""
        msg, calls = await self._call(
            monkeypatch, "get_plan", plan=_plan(status="closed"), plan_id=7
        )

        assert json.loads(msg)["status"] == "closed"
        assert calls == [("get_plan", 7, 1)]

    async def test_get_plan_without_any_plan_says_so(self, monkeypatch):
        msg, _ = await self._call(monkeypatch, "get_plan", latest=None)
        assert "未找到本会话" in msg


class TestRoundStateCapture:
    async def test_coding_get_plan_writes_plan_id_to_turn_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_get(db, *, session_id, include_drafts=False):
            return _plan(id=11, content="方案正文", steps=[])

        monkeypatch.setattr(plan_mod.dao, "get_latest_plan", fake_get)
        context = turn_context()
        token = var_child_runnable_config.set(tool_config(context))
        try:
            tool = next(
                t
                for t in build_plan_tools(_Db(), _session(), Settings(_env_file=None), reader="coding")
                if t.name == "get_plan"
            )
            await tool.ainvoke({})
        finally:
            var_child_runnable_config.reset(token)

        assert context.plan.plan_id == 11

    async def test_create_pr_records_the_reused_number(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Client:
            async def find_open_pull(self, *, head, base):
                return {"number": 88, "html_url": "https://example/pr/88"}

        monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
        context = turn_context(session=_session(), task=TaskContext(1, 1, "/repo", task_id=1))
        token = var_child_runnable_config.set(tool_config(context))
        try:
            tool = next(
                t
                for t in build_pr_tools(
                    Settings(_env_file=None),
                    GiteeRepo(owner="owner", repo="repo", token="t"), session_id=1,
                )
                if t.name == "create_pr"
            )
            await tool.ainvoke(
                {"title": "t", "head": "feature/x", "base": "master", "body": "b"}
            )
        finally:
            var_child_runnable_config.reset(token)

        assert context.pr.number == 88

    async def test_create_pr_records_a_new_number(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Client:
            async def find_open_pull(self, *, head, base):
                return None

            async def create_pr(self, *, title, head, base, body):
                return {"number": 99, "html_url": "https://example/pr/99"}

        monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
        context = turn_context(session=_session(), task=TaskContext(1, 1, "/repo", task_id=1))
        token = var_child_runnable_config.set(tool_config(context))
        try:
            tool = next(
                t
                for t in build_pr_tools(
                    Settings(_env_file=None),
                    GiteeRepo(owner="owner", repo="repo", token="t"), session_id=1,
                )
                if t.name == "create_pr"
            )
            await tool.ainvoke(
                {"title": "t", "head": "feature/x", "base": "master", "body": "b"}
            )
        finally:
            var_child_runnable_config.reset(token)

        assert context.pr.number == 99

    async def test_create_pr_registers_agent_pull_with_plan(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Client:
            async def find_open_pull(self, *, head, base):
                return None

            async def create_pr(self, *, title, head, base, body):
                return {
                    "number": 100,
                    "title": title,
                    "state": "open",
                    "html_url": "https://example/pr/100",
                    "user": {"login": "agent-owner"},
                    "head": {"ref": head, "sha": "a" * 40},
                    "base": {"ref": base},
                }

        seen: dict = {}

        async def fake_upsert(db, **kwargs):
            seen.update(kwargs)
            return _plan(id=1, state=kwargs["state"], remote_updated_at=None)

        monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
        monkeypatch.setattr(git_mod.dao, "upsert_pull_request", fake_upsert)
        context = turn_context(
            session=single_repo_session("s", 7, GiteeRepo(owner="owner", repo="repo")),
            task=TaskContext(7, 1, "/repo", task_id=1, plan_id=57),
        )
        context.plan.plan_id = 57
        token = var_child_runnable_config.set(tool_config(context))
        try:
            tool = next(
                t
                for t in build_pr_tools(
                    Settings(_env_file=None),
                    GiteeRepo(owner="owner", repo="repo", token="t"),
                    database=_Db(),
                    session_id=7,
                )
                if t.name == "create_pr"
            )
            await tool.ainvoke(
                {"title": "t", "head": "feature/x", "base": "master", "body": "b"}
            )
        finally:
            var_child_runnable_config.reset(token)

        assert seen["number"] == 100
        assert seen["plan_id"] == 57
        assert seen["session_id"] == 7
        assert seen["source"] == "agent"
        assert seen["mark_synced"] is True
        assert seen["head_sha"] == "a" * 40


def test_exports_plan_tools():
    names = [t.name for t in build_plan_tools(None, _session(), Settings(_env_file=None))]
    assert names == [
        "get_plan", "getPlanReference", "deletePlan", "listPlanRepositories",
        "create_plan", "updatePlanStatus", "getPlanDelivery", "recordPlanStep",
    ]


def test_coder_only_writes_progress_and_restricted_step_definitions():
    """Coder 只可回写进度和调整未执行步骤的技术依赖及读写范围。"""
    tools = build_subagent_tools(
        "coder",
        Settings(),
        web_search_tool=None,  # type: ignore[arg-type]
        fetch_url_tool=None,  # type: ignore[arg-type]
        runtime=SandboxRuntime(None, None),  # type: ignore[arg-type]
        database=object(),  # type: ignore[arg-type]  # 只用来通过 build_plan_tools 的真值判断
        session=_session(),
    )
    assert [t.name for t in tools] == [
        "getExecutionEnvironment",
        "get_plan",
        "recordPlanStep",
        "update_step_definition",
        "list_pr_comments",
        "read_repo_memory",
    ]
