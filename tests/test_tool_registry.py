"""按角色分配自定义工具的守卫测试。

「谁拿哪个工具」是行为契约的一部分：PR 评论的发布权只给 reviewer 与主智能体，
coder 可以**读**评论（自己拉审查原文）、但只回报、不自己评论（PR 上的回复统一由
主智能体按用户指示发出）。

``handoffTask`` 是支持交接的轮次在能力不足时的出口，由 ``handoff`` 单独装配。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.tools import BaseTool

from ai_coding_harness.agent.chat_model import ReasoningContentChatOpenAI
from ai_coding_harness.agent.profiles import (
    ORCHESTRATE_FORM,
    PLAN_FORM,
    QA_FORM,
)
from ai_coding_harness.agent.tokens.model_observation import ObservedChatAnthropic
from ai_coding_harness.config import Settings
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.session.task_context import TaskContext
from ai_coding_harness.session.workspace import Workspace
from ai_coding_harness.tools.environment import build_environment_tools
from ai_coding_harness.tools.git import GiteeRepo
from ai_coding_harness.tools.handoff import HandoffContext
from ai_coding_harness.tools.register import build_main_tools, build_subagent_tools
from tests.session_factory import single_repo_session

REPO = GiteeRepo(owner="owner", repo="repo", token="test-token")


def _fake(name: str) -> SimpleNamespace:
    """占位工具：只用于断言名字，真实构造需要联网/DB，不是本文件的关注点。"""
    return SimpleNamespace(name=name)


def _fake_backend() -> SimpleNamespace:
    """占位 backend：``save_repo_memory`` 的构造期不碰它，只在调用时才 await awrite。"""
    return SimpleNamespace(awrite=None)


def _names(tools) -> list[str]:
    return [t.name for t in tools]


def _subagent(role: str) -> list[str]:
    return _names(
        build_subagent_tools(
            role,
            Settings(),
            web_search_tool=_fake("web_search_tool"),  # type: ignore[arg-type]
            fetch_url_tool=_fake("fetch_url_tool"),  # type: ignore[arg-type]
            database=object(),  # type: ignore[arg-type]  # 只为通过 build_plan_tools 的真值判断
            session=single_repo_session(public_id="s", db_id=1, repo=REPO),
            runtime=SandboxRuntime(None, _fake_backend()),  # type: ignore[arg-type]
        )
    )


def _main() -> list[str]:
    return _names(
        build_main_tools(
            Settings(),
            _fake("web_search_tool"),  # type: ignore[arg-type]
            _fake("fetch_url_tool"),  # type: ignore[arg-type]
            single_repo_session("s", 1, REPO),
            SandboxRuntime(None, _fake_backend()),  # type: ignore[arg-type]
        )
    )


def _handoff(form: str) -> HandoffContext:
    """``HandoffContext`` 只是被闭包捕获，构建期不碰里面任何东西 —— 假件够用。"""
    return HandoffContext(
        manager=SimpleNamespace(),  # type: ignore[arg-type]
        settings=Settings(),
        form=form,
    )


def _main_with_handoff(form: str) -> list[str]:
    return _names(
        build_main_tools(
            Settings(),
            _fake("web_search_tool"),  # type: ignore[arg-type]
            _fake("fetch_url_tool"),  # type: ignore[arg-type]
            single_repo_session("s", 1, REPO),
            SandboxRuntime(None, _fake_backend()),  # type: ignore[arg-type]
            form=form,
            handoff=_handoff(form),
        )
    )


def test_registry_uses_bound_workspace_for_task_roles_only(monkeypatch):
    from ai_coding_harness.tools import register

    session = single_repo_session("s", 1, REPO, user_id=1)
    task = TaskContext(1, 8, "/project/plans/plan-79/repo-8", task_id=12, plan_id=79)
    runtime = Workspace(None, _fake_backend(), task)  # type: ignore[arg-type]
    args = (Settings(_env_file=None), _fake("search"), _fake("fetch"), session, runtime)
    env, reviews, contexts = [], [], []
    monkeypatch.setattr(
        register, "build_environment_tools",
        lambda backend, cwd, **kwargs: env.append((backend, cwd)) or [],
    )
    monkeypatch.setattr(register, "build_review_tools", lambda ctx: reviews.append(ctx) or [])
    monkeypatch.setattr(register, "build_work_task_tools", lambda ctx: contexts.append(ctx) or [])
    qa = build_main_tools(*args, database=object(), form=QA_FORM, handoff=_handoff(QA_FORM))
    assert not {"sync_repo_code", "openWorkTask"} & set(_names(qa))
    assert contexts[0].repository_only and reviews
    for form in (PLAN_FORM, ORCHESTRATE_FORM):
        build_main_tools(*args, database=object(), form=form)
    for role in ("coder", "planner", "reviewer"):
        build_subagent_tools(role, *args, database=object())
    assert env == [(runtime.backend, task.repo_dir)] * 4
    assert reviews and all(r.plan_id == 79 and r.repo_dir == task.repo_dir and r.backend is runtime.backend for r in reviews)
    assert contexts and all(c.session is session and c.task is task for c in contexts)


def test_main_can_read_and_post_pr_comments():
    """默认 Coding 主控工具，调度时只读取方案引用。"""
    assert _main() == [
        "web_search_tool",
        "fetch_url_tool",
        "get_pr_info",
        "list_pr_comments",
        "create_pr",
        "comment_pr",
        "close_pr",
        "getPlanReference",
        "getPlanDelivery",
        "get_plan",
        "refreshRepositoryMemory",
        "read_repo_memory",
        "openWorkTask", "recoverTaskBranch", "updateWorkTask",
        "closeWorkTask", "listPlanRepositories", "getReview", "getWorkTask",
    ]


def test_main_cannot_merge_pr():
    """合并必须由人工在 Gitee 上做：工具本身就不该存在。"""
    assert "merge_pr" not in _main()


def test_only_coding_main_can_request_memory_refresh():
    assert "refreshRepositoryMemory" in _main()
    assert "save_repo_memory" not in _main()
    for names in (_main_with_handoff(QA_FORM), _main_with_handoff(PLAN_FORM),
                  _subagent("planner"), _subagent("coder"), _subagent("reviewer")):
        assert "recoverTaskBranch" not in names
        assert "refreshRepositoryMemory" not in names
        assert "save_repo_memory" not in names


def test_coder_can_read_but_not_post_pr_comments():
    names = _subagent("coder")

    assert "create_pr" not in names
    # 读评论：用来自己拉审查原文（主控只给问题编号，不整段粘贴）
    assert "list_pr_comments" in names
    # 写评论：仍归主智能体
    assert "comment_pr" not in names


def test_reviewer_can_read_pr_comments_and_returns_review_to_main():
    assert _subagent("reviewer") == [
        "list_pr_comments",
        "get_pr_info",
        "save_review",
        "getReview",
        "prepare_local_review",
        "prepare_pr_review",
        "read_repo_memory",
    ]
    assert _subagent("reviewer") == [
        "list_pr_comments", "get_pr_info", "save_review", "getReview", "prepare_local_review", "prepare_pr_review",
        "read_repo_memory",
    ]


def test_main_owns_pr_creation_and_task_lifecycle():
    names = set(_main())

    assert "create_pr" in names
    assert {"getWorkTask", "openWorkTask"} <= names


def test_planner_gets_no_pr_tools():
    names = _subagent("planner")

    assert set(names) == {
        "web_search_tool",
        "fetch_url_tool",
        "listPlanRepositories",
        "create_plan",
        "get_plan",
        "deletePlan",
        "getExecutionEnvironment",
        "updatePlanStatus",
        "read_repo_memory",
    }


def test_reference_is_the_cheap_lookup():
    for form in (PLAN_FORM, ORCHESTRATE_FORM):
        names = _main_with_handoff(form)
        assert "getPlanReference" in names and "planExists" not in names


@pytest.mark.parametrize("form", [ORCHESTRATE_FORM, QA_FORM])
def test_other_forms_cannot_edit_plan_contents(form):
    assert not set(_main_with_handoff(form)) & {"create_plan", "deletePlan"}


def test_orchestrate_can_read_plan_contents_without_status_actions():
    names = set(_main_with_handoff(ORCHESTRATE_FORM))
    assert {"getPlanReference", "get_plan"} <= names
    assert "updatePlanStatus" not in names


@pytest.mark.parametrize(
    "form", [ORCHESTRATE_FORM, QA_FORM]
)
def test_qa_and_coding_can_hand_off(form):
    assert "handoffTask" in _main_with_handoff(form)


def test_handoff_is_optional():
    """不给 ``handoff`` 就不挂：脚本与单测直接建工具时不必凑一个会话上下文。"""
    assert "handoffTask" not in _main()


def test_subagents_cannot_hand_off():
    """交接是**主控**的出口：子智能体只回报结论，做不了就说做不了。"""
    for role in ("planner", "coder", "reviewer"):
        assert "handoffTask" not in _subagent(role)


@pytest.mark.parametrize("form", [QA_FORM, PLAN_FORM, ORCHESTRATE_FORM])
async def test_same_role_tool_names_and_schemas_without_database_or_checkout(form):
    from ai_coding_harness.session.context import Session

    def assemble(session, backend, database):
        tools = build_main_tools(Settings(), _fake("search"), _fake("fetch"), session,
                                 SandboxRuntime(None, backend), form=form, database=database, handoff=_handoff(form))
        return {tool.name: tool for tool in tools if hasattr(tool, "args_schema")}

    absent = assemble(Session("s", 1, user_id=1), None, None)
    present = assemble(single_repo_session("s", 1, REPO), _fake_backend(), object())
    assert absent.keys() == present.keys()
    for name in present:
        assert absent[name].args == present[name].args
    assert "数据库" in await absent["getWorkTask"].ainvoke({})


@pytest.mark.parametrize("role", [QA_FORM, PLAN_FORM, ORCHESTRATE_FORM, "planner", "coder", "reviewer"])
def test_registered_role_tools_bind_offline_for_both_providers(role):
    session = single_repo_session("s", 1, REPO, user_id=1)
    args = (Settings(_env_file=None), _fake("search"), _fake("fetch"), session, SandboxRuntime(None, _fake_backend()))
    if role in (QA_FORM, PLAN_FORM, ORCHESTRATE_FORM):
        registered = build_main_tools(*args, database=object(), form=role, handoff=_handoff(role))
    else:
        registered = build_subagent_tools(role, *args, database=object())
    tools = [item for item in registered if isinstance(item, BaseTool)]
    names = [item.name for item in tools]
    assert len(names) == len(set(names)) and "read_repo_memory" in names
    assert not set(names).intersection({"startTaskWork", "startTaskGit", "inspectRepository",
                                        "prepareTaskRepository", "latestReview", "recordTaskSubmission"})
    options = {"model": "test", "api_key": "test", "base_url": "https://offline.test"}
    openai = ReasoningContentChatOpenAI(**options).bind_tools(tools).kwargs["tools"]
    anthropic = ObservedChatAnthropic(**options).bind_tools(tools).kwargs["tools"]
    for name, left, right in zip(names, openai, anthropic, strict=True):
        assert name == left["function"]["name"] == right["name"]
        a, b = left["function"]["parameters"], right["input_schema"]
        assert a["type"] == b["type"] == "object"
        assert set(a.get("required", [])) == set(b.get("required", []))
        assert set(a["properties"]) == set(b["properties"])
        if name == "refreshRepositoryMemory":
            for schema in (a, b):
                assert schema["required"] == ["session_repo_id"]
                flag = schema["properties"]["force_rebuild"]
                assert flag["type"] == "boolean" and flag["default"] is False and flag["description"]
        assert not {"runtime", "tool_call_id", "allowed_actions"} & a["properties"].keys()


async def test_missing_services_and_invalid_inputs_are_fact_only_errors():
    session = single_repo_session("s", 1, REPO, user_id=1)
    args = (Settings(_env_file=None), _fake("search"), _fake("fetch"), session, SandboxRuntime(None, _fake_backend()))
    tools = {item.name: item for item in build_main_tools(*args)}
    for name, params, code in (
        ("getWorkTask", {}, "SERVICE_UNAVAILABLE"),
        ("openWorkTask", {"target": {"unknown_secret": "private_value"}}, "INVALID_ARGUMENTS"),
        ("refreshRepositoryMemory", {"session_repo_id": 1}, "SERVICE_UNAVAILABLE"),
        ("read_repo_memory", {"path": "index.md"}, "MEMORY_UNAVAILABLE"),
    ):
        error = json.loads(await tools[name].ainvoke(params))
        assert error["ok"] is False and error["code"] == code
        assert error["message"] and set(error) <= {"ok", "code", "message", "details"}
        assert "unknown_secret" not in str(error) and "private_value" not in str(error)


@pytest.mark.parametrize("exception", [False, True])
async def test_environment_probe_does_not_expose_raw_failure(exception):
    probe = AsyncMock(return_value=SimpleNamespace(exit_code=2, output="private_output"))
    if exception:
        probe.side_effect = RuntimeError("private_error")
    [tool] = build_environment_tools(SimpleNamespace(aexecute=probe), "/project")
    invalid = json.loads(await tool.ainvoke({"commands": ["private_input;"]}))
    assert invalid["code"] == "INVALID_ARGUMENTS" and "private_input" not in str(invalid)
    probe.assert_not_awaited()
    result = json.loads(await tool.ainvoke({}))
    assert result["ok"] is False and result["code"] == "PROBE_FAILED"
    assert result["details"] == ({"error_type": "RuntimeError"} if exception else {"exit_code": 2})
    assert "private_" not in str(result)
