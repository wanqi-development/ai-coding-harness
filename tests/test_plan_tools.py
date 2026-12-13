"""方案查询、关闭、角色工具注册及交付关联测试。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from langchain_core.runnables.config import var_child_runnable_config

from ai_coding_harness.agent.turn_state import TurnState
from ai_coding_harness.config import Settings
from ai_coding_harness.tools import git as git_mod
from ai_coding_harness.tools import plan as plan_mod
from ai_coding_harness.tools.git import GiteeRepo, build_pr_tools
from ai_coding_harness.tools.plan import (
    PlanContext,
    _format_plan,
    build_plan_tools,
)
from ai_coding_harness.tools.register import build_subagent_tools


def _ctx() -> PlanContext:
    return PlanContext(session_db_id=1, owner="owner", repo="repo")


def _plan(**over) -> SimpleNamespace:
    base = {"id": 7, "status": "pending", "title": None, "content": "正文", "steps": None}
    base.update(over)
    return SimpleNamespace(**base)


class _Db:
    @asynccontextmanager
    async def session(self):
        yield None


class TestFormatPlan:
    def test_renders_each_step_with_status(self):
        text = _format_plan(
            _plan(
                steps=[
                    {
                        "index": 1,
                        "goal": "改 A",
                        "status": "done",
                        "files": ["a.py"],
                        "done_criteria": "测试过",
                    },
                    {"index": 2, "goal": "改 B", "status": "running"},
                ]
            )
        )
        assert "plan_id=7" in text
        assert "1. [done] 改 A" in text
        assert "   - 涉及文件：['a.py']" in text
        assert "   - 完成标准：测试过" in text
        assert "2. [running] 改 B" in text

    def test_missing_status_renders_as_pending(self):
        text = _format_plan(_plan(steps=[{"index": 1, "goal": "改 A"}]))
        assert "1. [pending] 改 A" in text

    def test_non_dict_step_falls_back_to_plain_line(self):
        text = _format_plan(_plan(steps=["历史遗留的纯文本步骤"]))
        assert "1. 历史遗留的纯文本步骤" in text

    def test_omits_step_section_when_no_steps(self):
        assert "## 步骤" not in _format_plan(_plan())


class TestPlanExists:
    """``planExists``：按 id 判「还能不能拿去实施」，**只回一个布尔、不拉正文**。

    2026-10-13 用户口径：主控在派 coder 之前只要确认「这份方案还在、还没被执行」，
    方案正文是大对象（一份一万字），不该为了判存在性把它整个读回来。
    """

    class _Db:
        @asynccontextmanager
        async def session(self):
            yield None

    async def _call(self, monkeypatch, status: str | None, plan_id: int = 7):
        seen: dict = {}

        async def fake_status(db, *, session_id, plan_id):
            seen.update(session_id=session_id, plan_id=plan_id)
            return status

        async def no_full_read(*_a, **_kw):
            raise AssertionError("判存在性不该拉正文（那是大对象）")

        monkeypatch.setattr(plan_mod.dao, "plan_status", fake_status)
        monkeypatch.setattr(plan_mod.dao, "get_plan", no_full_read)
        tool = next(
            t for t in build_plan_tools(self._Db(), _ctx()) if t.name == "planExists"
        )
        return await tool.ainvoke({"plan_id": plan_id}), seen

    async def test_a_pending_plan_is_true(self, monkeypatch):
        assert await self._call(monkeypatch, "pending") == (True, {"session_id": 1, "plan_id": 7})

    async def test_a_closed_plan_is_false(self, monkeypatch):
        """软删（closed）＝ 用户已经把它删了，不能再拿去实施。"""
        result, _ = await self._call(monkeypatch, "closed")

        assert result is False

    async def test_a_done_plan_is_false(self, monkeypatch):
        """执行完的也不能再派 coder（那会重复实施）。"""
        result, _ = await self._call(monkeypatch, "done")

        assert result is False

    async def test_a_missing_plan_is_false(self, monkeypatch):
        """不存在 / 不属于本会话：``plan_status`` 返回 None。"""
        result, _ = await self._call(monkeypatch, None, plan_id=999)

        assert result is False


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

        async def fake_get_latest(db, *, session_id):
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
        tool = next(t for t in build_plan_tools(self._Db(), _ctx()) if t.name == name)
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
        msg, calls = await self._call(monkeypatch, "getPlan", latest=_plan(content="最新正文"))

        assert "最新正文" in msg
        assert calls == [("get_latest", 1)]

    async def test_get_plan_by_id_can_read_a_deleted_one(self, monkeypatch):
        """软删之后记录还在：按 id 仍读得到（状态里看得见 closed）。"""
        msg, calls = await self._call(
            monkeypatch, "getPlan", plan=_plan(status="closed"), plan_id=7
        )

        assert "状态=closed" in msg
        assert calls == [("get_plan", 7, 1)]

    async def test_get_plan_without_any_plan_says_so(self, monkeypatch):
        msg, _ = await self._call(monkeypatch, "getPlan", latest=None)
        assert "还没有方案" in msg


class TestRoundStateCapture:
    async def test_get_unexecuted_plan_writes_plan_id_to_turn_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_get(db, *, session_id):
            return _plan(id=11, content="方案正文", steps=[])

        monkeypatch.setattr(plan_mod.dao, "get_unexecuted_plan", fake_get)
        state = TurnState()
        token = var_child_runnable_config.set(
            {"configurable": {"turn_state": state}}
        )
        try:
            tool = next(
                t
                for t in build_plan_tools(_Db(), _ctx())
                if t.name == "get_unexecuted_plan"
            )
            await tool.ainvoke({})
        finally:
            var_child_runnable_config.reset(token)

        assert state.plan_id == 11

    async def test_create_pr_records_the_reused_number(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Client:
            async def find_open_pull(self, *, head, base):
                return {"number": 88, "html_url": "https://example/pr/88"}

        monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
        state = TurnState()
        token = var_child_runnable_config.set(
            {"configurable": {"turn_state": state}}
        )
        try:
            tool = next(
                t
                for t in build_pr_tools(
                    Settings(_env_file=None),
                    GiteeRepo(owner="owner", repo="repo", token="t"),
                )
                if t.name == "create_pr"
            )
            await tool.ainvoke(
                {"title": "t", "head": "feature/x", "base": "master", "body": "b"}
            )
        finally:
            var_child_runnable_config.reset(token)

        assert state.pr == 88

    async def test_create_pr_records_a_new_number(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Client:
            async def find_open_pull(self, *, head, base):
                return None

            async def create_pr(self, *, title, head, base, body):
                return {"number": 99, "html_url": "https://example/pr/99"}

        monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
        state = TurnState()
        token = var_child_runnable_config.set(
            {"configurable": {"turn_state": state}}
        )
        try:
            tool = next(
                t
                for t in build_pr_tools(
                    Settings(_env_file=None),
                    GiteeRepo(owner="owner", repo="repo", token="t"),
                )
                if t.name == "create_pr"
            )
            await tool.ainvoke(
                {"title": "t", "head": "feature/x", "base": "master", "body": "b"}
            )
        finally:
            var_child_runnable_config.reset(token)

        assert state.pr == 99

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
            return _plan(id=1)

        monkeypatch.setattr(git_mod, "build_git_client", lambda *_a, **_kw: _Client())
        monkeypatch.setattr(git_mod.dao, "upsert_pull_request", fake_upsert)
        state = TurnState(plan_id=57)
        token = var_child_runnable_config.set(
            {"configurable": {"turn_state": state}}
        )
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
    names = [t.name for t in build_plan_tools(None, _ctx())]
    assert names == [
        "getPlan",
        "getPlanReference",
        "planExists",
        "deletePlan",
        "get_unexecuted_plan",
        "updatePlanStatus",
        "listPlanRepositories",
        "createPlanDraft",
        "getPlanDraft",
        "revisePlan",
        "savePlanSteps",
        "publishPlan",
        "getPlanDelivery",
        "readPlanStep",
        "recordPlanStep",
        "resetPlanStatus",
    ]


def test_coder_only_writes_the_progress_not_the_plan():
    """进度回写留在 coder 手上（实施期间的实时进度靠它）；方案内容的改动不归它。"""
    repo = GiteeRepo(owner="owner", repo="repo", token="test-token")
    tools = build_subagent_tools(
        "coder",
        Settings(),
        web_search_tool=None,  # type: ignore[arg-type]
        fetch_url_tool=None,  # type: ignore[arg-type]
        repo=repo,
        database=object(),  # type: ignore[arg-type]  # 只用来通过 build_plan_tools 的真值判断
        plan_ctx=_ctx(),
    )
    assert [t.name for t in tools] == [
        "readPlanStep",
        "recordPlanStep",
        "list_pr_comments",
    ]
