"""意图 → 形态 → 工具 / 提示词的装配守卫。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.session_factory import single_repo_session
from ai_coding_harness.agent import profiles as profiles_module
from ai_coding_harness.agent.middleware.assembly import MiddlewareContext, get_middleware
from ai_coding_harness.agent.profiles import PLAN_FORM
from ai_coding_harness.agent.prompts import (
    CODER_PROMPT,
    ORCHESTRATE_FORM,
    PLANNER_PROMPT,
    QA_FORM,
    REVIEWER_PROMPT,
    build_main_prompt,
)
from ai_coding_harness.agent.subagents import build_subagents
from ai_coding_harness.config import Settings
from ai_coding_harness.server.intent import TASK_TYPES
from ai_coding_harness.tools.git import GiteeRepo
from ai_coding_harness.tools.handoff import HandoffContext
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.tools.register import build_main_tools

REPO = GiteeRepo(owner="owner", repo="repo", token="test-token")


def _fake(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name)


def _main_tools(form: str, *, review_only: bool = False) -> list[str]:
    handoff = HandoffContext(
        manager=SimpleNamespace(),  # type: ignore[arg-type]
        runtime=SimpleNamespace(sandbox=None, backend=None, agents={}),  # type: ignore[arg-type]
        session=SimpleNamespace(public_id="pub-1"),  # type: ignore[arg-type]
        settings=Settings(),
        form=form,
    )
    tools = build_main_tools(
        Settings(),
        _fake("web_search_tool"),  # type: ignore[arg-type]
        _fake("fetch_url_tool"),  # type: ignore[arg-type]
        single_repo_session("s", 1, REPO, user_id=1),
        SandboxRuntime(None, SimpleNamespace(awrite=None)),  # type: ignore[arg-type]
        form=form,
        database=object(),  # type: ignore[arg-type]
        handoff=handoff,
        review_only=review_only,
    )
    return [tool.name for tool in tools]


class TestIntentToProfile:
    def test_mapping_table(self) -> None:
        assert profiles_module.profile_for("qa").form == QA_FORM
        assert profiles_module.profile_for("plan").form == PLAN_FORM
        assert profiles_module.profile_for("coding").form == ORCHESTRATE_FORM

    def test_qa_and_plan_run_without_subagents(self) -> None:
        assert profiles_module.profile_for("qa").subagents == ()
        assert profiles_module.profile_for("plan").subagents == ()
        review = profiles_module.profile_for("review")
        assert review.form == ORCHESTRATE_FORM
        assert review.subagents == ("reviewer",)
        assert review.review_only and not review.can_deliver
        assert profiles_module.profile_for("coding").subagents == (
            "planner",
            "coder",
            "reviewer",
        )

    def test_every_task_type_is_profiled(self) -> None:
        assert set(TASK_TYPES) == profiles_module.PROFILED_INTENTS

    def test_unknown_falls_back_to_the_full_assembly(self) -> None:
        full = profiles_module.profile_for("coding")
        assert profiles_module.profile_for("unknown") is full


class TestMiddlewareAssembly:
    @pytest.mark.parametrize(
        ("intent", "role", "policy_name", "memory_writable"),
        [
            ("qa", "main", "qa", True),
            ("plan", "main", "planning", False),
            ("review", "main", "planning", False),
            ("review", "reviewer", "reviewer", True),
            ("coding", "main", "orchestrate", True),
            ("coding", "planner", "planner", False),
            ("coding", "coder", "coder", True),
            ("coding", "reviewer", "reviewer", True),
        ],
    )
    def test_order_and_policy_per_intent(self, intent, role, policy_name, memory_writable):
        safety, approval = SimpleNamespace(), SimpleNamespace()
        context = MiddlewareContext(
            settings=Settings(_env_file=None, context_summary_enabled=False),
            repo=REPO,
            backend=SimpleNamespace(),
            safety=safety,
            git_approval=approval,
        )
        profile = profiles_module.profile_for(intent)
        stack = get_middleware(profile, role=role, model=SimpleNamespace(), context=context)

        expected = [
            "ExecutionAuditMiddleware", "ToolCallLimitMiddleware", "ToolBudgetMiddleware", "BoundaryMiddleware",
            "MemoryMiddleware", "ReadGuardMiddleware",
        ]
        if role == "main" and profile.form not in (profiles_module.QA_FORM, profiles_module.PLAN_FORM):
            expected.append("DelegationGateMiddleware")
        expected.extend([
            "LoopGuardMiddleware", "ToolCallIdMiddleware", "PromptContextMiddleware",
            "PIIMiddleware", "RedactionMiddleware", "SkillToolValidationMiddleware", "ModelRedactionMiddleware",
            "HistoryRepairMiddleware",
        ])
        if role == "coder":
            expected.append("PlanStepContextMiddleware")
        expected.extend([
            "ReasoningHistoryMiddleware", "StreamUsageMiddleware", "ExecutionModelAuditMiddleware",
            "LoggingMiddleware", "ModelRetryMiddleware",
        ])

        assert [type(middleware).__name__ for middleware in stack] == expected
        boundary, memory = stack[3:5]
        assert boundary._policy.name == policy_name
        assert boundary._safety is safety
        assert boundary._approval is approval
        assert memory._persist_migration is memory_writable

    def test_instances_are_local_to_each_build(self):
        profile = profiles_module.profile_for("coding")
        context = MiddlewareContext(
            settings=Settings(_env_file=None, context_summary_enabled=False),
            repo=REPO,
            backend=SimpleNamespace(),
        )
        model = SimpleNamespace()
        first = get_middleware(profile, role="coder", model=model, context=context)
        second = get_middleware(profile, role="coder", model=model, context=context)
        main = get_middleware(profile, model=model, context=context)

        assert all(left is not right for left, right in zip(first, second, strict=True))
        assert first[3] is not main[3]

    def test_role_outside_the_profile_is_rejected(self):
        with pytest.raises(ValueError, match="coder"):
            get_middleware(
                profiles_module.profile_for("plan"),
                role="coder",
                model=SimpleNamespace(),
                context=MiddlewareContext(settings=Settings(_env_file=None)),
            )


def test_planner_can_discover_bootstrap_skill_in_the_configured_directory():
    skills_dir = "/sandbox/custom-skills"
    specs = build_subagents(
        tools_by_role={"planner": [], "coder": [], "reviewer": []},
        model_for=lambda _role: SimpleNamespace(),
        middleware_for=lambda _role, _model: [],
        planner_skills_dir=skills_dir,
    )

    assert {spec["name"]: spec["skills"] for spec in specs if "skills" in spec} == {
        "planner": [skills_dir],
    }


class TestMainTools:
    def test_qa_can_write_analysis_memory_but_no_pr_or_plan_writes(self) -> None:
        names = _main_tools(QA_FORM)

        assert "get_pr_info" in names
        assert "list_pr_comments" in names
        assert "read_repo_memory" in names
        assert "save_repo_memory" in names
        assert "sync_repo_code" in names
        for name in (
            "comment_pr",
            "close_pr",
            "create_pr",
            "publishPlan",
            "revisePlan",
            "task",
        ):
            assert name not in names

    def test_independent_plan_has_planning_but_no_execution_tools(self) -> None:
        assert set(_main_tools(PLAN_FORM)) == {
            "web_search_tool", "fetch_url_tool", "get_pr_info", "list_pr_comments",
            "getPlanReference", "read_repo_memory", "save_repo_memory",
            "openWorkTask", "create_plan", "get_plan",
            "deletePlan", "updatePlanStatus", "getExecutionEnvironment", "listPlanRepositories",
        }

    def test_orchestrate_has_the_full_crew_tools(self) -> None:
        names = _main_tools(ORCHESTRATE_FORM)

        assert "save_repo_memory" in names
        assert "comment_pr" in names
        assert "close_pr" in names
        assert "create_pr" in names
        assert "getPlanReference" in names
        assert "planExists" not in names
        for name in (
            "getActiveWorkTask",
            "openWorkTask",
            "recordTaskSubmission",
            "updateWorkTask",
        ):
            assert name in names

    def test_review_main_has_only_review_and_comment_tools(self) -> None:
        assert set(_main_tools(ORCHESTRATE_FORM, review_only=True)) == {
            "web_search_tool", "fetch_url_tool", "get_pr_info", "list_pr_comments",
            "openWorkTask", "latestReview", "comment_pr", "read_repo_memory",
        }

    @pytest.mark.parametrize("form", [QA_FORM, ORCHESTRATE_FORM])
    def test_every_form_can_hand_off(self, form: str) -> None:
        assert "handoffTask" in _main_tools(form)


class TestPrompts:
    def test_all_intents_have_profiles(self) -> None:
        assert set(profiles_module.PROFILED_INTENTS) == {
            "qa",
            "plan",
            "review",
            "coding",
            "skill-manager",
        }
        assert set(profiles_module._PROFILES) == {
            "qa",
            "plan",
            "review",
            "coding",
            "skill-manager",
        }

    def test_qa_merges_lookup_and_analysis(self) -> None:
        prompt = build_main_prompt("https://gitee.com/o/r.git", form=QA_FORM)

        assert "问答、解释与排查" in prompt
        assert "分析、解释与排查" in prompt
        assert "`/ai_coding/output/`：**本轮不用" in prompt

    def test_plan_form_builds_the_standalone_prompt(self) -> None:
        prompt = build_main_prompt("https://gitee.com/o/r.git", form=PLAN_FORM)

        assert "你是独立的方案智能体 Plan" in prompt
        assert "再委派 `planner`" not in prompt
        assert "https://gitee.com/o/r.git" in prompt

    def test_review_prompt_delegates_without_defining_an_implementation_flow(self) -> None:
        prompt = build_main_prompt("https://gitee.com/o/r.git", review_only=True)
        assert "委派 reviewer" in prompt
        assert "用户明确要求" in prompt and "comment_pr" in prompt
        assert "openWorkTask" not in prompt

    def test_orchestrate_reviews_and_fixes_through_the_same_crew(self) -> None:
        prompt = build_main_prompt("https://gitee.com/o/r.git")

        assert '通过 `task` 派发 `reviewer`' in prompt
        assert 'save_review(stage="local")' in prompt
        assert "所有工作区和 Git 写操作都用 `task` 交给 `coder`" in prompt

    def test_coding_responsibilities_are_built_into_the_form_prompt(self) -> None:
        prompt = build_main_prompt("https://gitee.com/o/r.git")

        assert "## 你的职责" in prompt
        assert "## 编码形态工作流程" not in prompt
        assert "openWorkTask" in prompt
        assert "recordTaskSubmission" in prompt
        assert "本轮意图：" not in prompt

    def test_subagent_prompts_remain_distinct(self) -> None:
        assert PLANNER_PROMPT != CODER_PROMPT
        assert CODER_PROMPT != REVIEWER_PROMPT
