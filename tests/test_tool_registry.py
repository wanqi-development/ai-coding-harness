"""按角色分配自定义工具的守卫测试。

「谁拿哪个工具」是行为契约的一部分：PR 评论的发布权只给 reviewer 与主智能体，
coder 可以**读**评论（自己拉审查原文）、但只回报、不自己评论（PR 上的回复统一由
主智能体按用户指示发出）。

``handoffTask`` 是**所有形态**的出口，所以它不在 ``_FORM_TOOLS`` 那张表里 —— 表裁的是
「这个形态有什么能力」，而交接恰恰是能力不够时的出路。这里也一并钉住。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_coding_harness.agent.profiles import (
    ORCHESTRATE_FORM,
    QA_FORM,
)
from ai_coding_harness.config import Settings
from ai_coding_harness.tools.git import GiteeRepo
from ai_coding_harness.tools.handoff import HandoffContext
from ai_coding_harness.tools.plan import PlanContext
from ai_coding_harness.tools.register import build_main_tools, build_subagent_tools

REPO = GiteeRepo(owner="owner", repo="repo", token="test-token")


def _fake(name: str) -> SimpleNamespace:
    """占位工具：只用于断言名字，真实构造需要联网/DB，不是本文件的关注点。"""
    return SimpleNamespace(name=name)


def _fake_backend() -> SimpleNamespace:
    """占位 backend：``save_repo_memory`` 的构造期不碰它，只在调用时才 await awrite。"""
    return SimpleNamespace(awrite=None)


def _names(tools) -> list[str]:
    return [t.name for t in tools]


def _subagent(role: str, *, review_only: bool = False) -> list[str]:
    return _names(
        build_subagent_tools(
            role,
            Settings(),
            web_search_tool=_fake("web_search_tool"),  # type: ignore[arg-type]
            fetch_url_tool=_fake("fetch_url_tool"),  # type: ignore[arg-type]
            repo=REPO,
            database=object(),  # type: ignore[arg-type]  # 只为通过 build_plan_tools 的真值判断
            plan_ctx=PlanContext(session_db_id=1, owner="owner", repo="repo"),
            backend=_fake_backend(),  # type: ignore[arg-type]
            review_only=review_only,
        )
    )


def _main() -> list[str]:
    return _names(
        build_main_tools(
            Settings(),
            _fake("web_search_tool"),  # type: ignore[arg-type]
            _fake("fetch_url_tool"),  # type: ignore[arg-type]
            REPO,
            _fake_backend(),  # type: ignore[arg-type]
        )
    )


def _handoff(form: str) -> HandoffContext:
    """``HandoffContext`` 只是被闭包捕获，构建期不碰里面任何东西 —— 假件够用。"""
    return HandoffContext(
        manager=SimpleNamespace(),  # type: ignore[arg-type]
        runtime=SimpleNamespace(sandbox=None, backend=None, agents={}),  # type: ignore[arg-type]
        session=SimpleNamespace(public_id="pub-1"),  # type: ignore[arg-type]
        settings=Settings(),
        form=form,
    )


def _main_with_handoff(form: str, *, planning_only: bool = False) -> list[str]:
    return _names(
        build_main_tools(
            Settings(),
            _fake("web_search_tool"),  # type: ignore[arg-type]
            _fake("fetch_url_tool"),  # type: ignore[arg-type]
            REPO,
            _fake_backend(),  # type: ignore[arg-type]
            form=form,
            handoff=_handoff(form),
            planning_only=planning_only,
        )
    )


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
        "get_unexecuted_plan",
        "updatePlanStatus",
        "resetPlanStatus",
        "planExists",
        "save_repo_memory",
        "read_repo_memory",
    ]


def test_main_cannot_merge_pr():
    """合并必须由人工在 Gitee 上做：工具本身就不该存在。"""
    assert "merge_pr" not in _main()


def test_only_main_agents_can_write_memory():
    assert "save_repo_memory" in _main()
    assert "save_repo_memory" in _main_with_handoff(QA_FORM)
    assert "save_repo_memory" in _main_with_handoff(ORCHESTRATE_FORM, planning_only=True)
    for role in ("planner", "coder", "reviewer"):
        assert "save_repo_memory" not in _subagent(role)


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
        "latestReview",
        "read_repo_memory",
    ]
    assert _subagent("reviewer", review_only=True) == [
        "list_pr_comments", "get_pr_info", "save_review", "latestReview", "prepare_pr_review",
        "read_repo_memory",
    ]


def test_main_owns_pr_creation_and_task_lifecycle():
    names = set(_main())

    assert "create_pr" in names
    assert "getActiveWorkTask" not in names  # 无 DB 时任务工具不组装


def test_planner_gets_no_pr_tools():
    names = _subagent("planner")

    assert set(names) == {
        "web_search_tool",
        "fetch_url_tool",
        "createPlanDraft",
        "getPlanDraft",
        "savePlanSteps",
        "publishPlan",
        "getPlan",
        "updatePlan",
        "updatePlanSteps",
        "deletePlan",
        "reportPlanning",
        "getExecutionEnvironment",
        "updatePlanStatus",
        "read_repo_memory",
    }


def test_planning_main_does_not_get_plan_crud_tools():
    names = _main_with_handoff(ORCHESTRATE_FORM, planning_only=True)

    for name in (
        "createPlanDraft", "savePlanSteps", "publishPlan",
        "getPlan", "updatePlan", "updatePlanSteps", "deletePlan",
    ):
        assert name not in names, name


def test_plan_exists_is_the_cheap_lookup():
    """``planExists`` 是只回布尔的轻量查询：两个形态都该拿到它（2026-10-13 用户口径）。

    plan 形态用它代替「为了判存在性把一万字正文读回来」，coding 形态用它做「派 coder 之前
    确认那份方案还能实施」—— 正文让 coder 自己用 ``get_unexecuted_plan`` 取。
    """
    assert "planExists" in _main_with_handoff(ORCHESTRATE_FORM, planning_only=True)
    assert "planExists" in _main_with_handoff(ORCHESTRATE_FORM)


@pytest.mark.parametrize("form", [ORCHESTRATE_FORM, QA_FORM])
def test_other_forms_have_no_plan_crud_tools(form):
    """别的形态不该拿到改方案的工具：qa 不碰方案，orchestrate 只管编排。"""
    names = set(_main_with_handoff(form))

    assert not (names & {"getPlan", "updatePlan", "updatePlanSteps", "deletePlan"}), form


def test_orchestrate_can_look_up_an_unexecuted_plan_but_not_edit_one():
    names = set(_main_with_handoff(ORCHESTRATE_FORM))

    assert {"getPlanReference", "get_unexecuted_plan"} <= names
    assert not (
        names & {
            "storePlan", "createPlanDraft", "savePlanSteps", "publishPlan",
            "getPlan", "updatePlan", "updatePlanSteps", "deletePlan",
        }
    )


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
