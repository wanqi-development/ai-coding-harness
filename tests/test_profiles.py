"""意图 → 形态 → 工具 / 提示词的装配守卫。"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain.agents.middleware import AgentMiddleware

from ai_coding_harness.agent import profiles as profiles_module
from ai_coding_harness.agent.middleware import adapters
from ai_coding_harness.agent.middleware.assembly import MIDDLEWARE_CONFIG, get_middleware
from ai_coding_harness.agent.middleware.base import MiddlewareProvider
from ai_coding_harness.agent.middleware.boundary import BoundaryMiddleware
from ai_coding_harness.agent.middleware.logging import LoggingMiddleware
from ai_coding_harness.agent.middleware.role_skills import RoleSkillsMiddleware
from ai_coding_harness.agent.model_errors import is_retryable_model_error
from ai_coding_harness.agent.profiles import PLAN_FORM
from ai_coding_harness.agent.prompts import (
    CODER_PROMPT,
    ORCHESTRATE_FORM,
    PLANNER_PROMPT,
    QA_FORM,
    REVIEWER_PROMPT,
    build_main_prompt,
)
from ai_coding_harness.backends.composite import build_composite_backend
from ai_coding_harness.backends.opensandbox_backend import OpenSandboxBackend
from ai_coding_harness.config import Settings
from ai_coding_harness.constants.paths import draft_root, import_root
from ai_coding_harness.server.intent import TASK_TYPES
from ai_coding_harness.session import manager as manager_module
from ai_coding_harness.session.sandbox_runtime import SandboxRuntime
from ai_coding_harness.tools.git import GiteeRepo
from ai_coding_harness.tools.handoff import HandoffContext
from ai_coding_harness.tools.register import build_main_tools
from tests.agent_middleware import middleware_context
from tests.session_factory import single_repo_session

REPO = GiteeRepo(owner="owner", repo="repo", token="test-token")


def _fake(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name)


def _main_tools(form: str, *, review_only: bool = False) -> list[str]:
    handoff = HandoffContext(
        manager=SimpleNamespace(),  # type: ignore[arg-type]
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
    def test_every_profile_has_an_ordered_stack_without_duplicates(self):
        forms = {profiles_module.profile_for(intent).form for intent in TASK_TYPES}
        assert set(MIDDLEWARE_CONFIG) == forms
        for providers in MIDDLEWARE_CONFIG.values():
            assert len(providers) == len(set(providers))
            assert all(issubclass(provider, MiddlewareProvider) for provider in providers)

    def test_form_configuration_controls_main_and_child_order(self, monkeypatch):
        class First(AgentMiddleware, MiddlewareProvider):
            pass

        class Second(AgentMiddleware, MiddlewareProvider):
            pass

        monkeypatch.setitem(MIDDLEWARE_CONFIG, ORCHESTRATE_FORM, (Second, First))
        for intent, role in (("coding", "main"), ("coding", "coder"), ("review", "reviewer")):
            context = middleware_context(role, SimpleNamespace(), intent=intent)
            assert [type(item) for item in get_middleware(context)] == [Second, First]
        qa = middleware_context("main", SimpleNamespace(), intent="qa")
        assert not any(isinstance(item, (First, Second)) for item in get_middleware(qa))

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
        profile = profiles_module.profile_for(intent)
        context = middleware_context(
            role, SimpleNamespace(), profile=profile,
            settings=Settings(_env_file=None, context_summary_enabled=False),
            backend=SimpleNamespace(),
        )
        stack = get_middleware(context)

        expected = [
            "ExecutionAuditMiddleware", "ToolCallLimitMiddleware", "ToolBudgetMiddleware", "BoundaryMiddleware",
            "MemoryMiddleware", "ReadGuardMiddleware",
        ]
        if role == "main" and intent == "coding":
            expected.append("WorkTaskBindingMiddleware")
        if role == "main" and intent in ("coding", "review"):
            expected.append("DelegationGateMiddleware")
        expected.extend([
            "LoopGuardMiddleware", "ToolCallIdMiddleware", "PromptContextMiddleware",
            "PIIMiddleware", "RedactionMiddleware", "SkillToolValidationMiddleware", "ModelRedactionMiddleware",
            *(["SkillSyncMiddleware"] if role == "main" else []),
            "HistoryRepairMiddleware",
            *(["TodoBindingMiddleware"] if role == "main" else ["TodoUpdatesMiddleware"]),
            "RoleSkillsMiddleware",
            "ReasoningHistoryMiddleware", "StreamUsageMiddleware", "ExecutionModelAuditMiddleware",
            "LoggingMiddleware", "ModelRetryMiddleware",
        ])

        assert [type(middleware).__name__ for middleware in stack] == expected
        boundary, memory = stack[3:5]
        assert boundary._policy.name == policy_name
        assert boundary._safety is context.services.safety
        assert boundary._approval.session_id == context.session.db_id
        expected_root = context.settings.sandbox_project_dir if intent == "qa" else context.runtime.task.repo_dir
        assert boundary._approval.repo_dir == boundary._policy.project_root == expected_root
        assert boundary._approval.backend is context.runtime.backend
        assert memory._persist_migration is memory_writable
        [skills] = [mw for mw in stack if isinstance(mw, RoleSkillsMiddleware)]
        assert skills._role == ("planner" if intent == "plan" else context.model_role)

    def test_instances_are_local_to_each_build(self):
        context = middleware_context(
            "coder", SimpleNamespace(),
            settings=Settings(_env_file=None, context_summary_enabled=False),
            backend=SimpleNamespace(),
        )
        first = get_middleware(context)
        second = get_middleware(context)
        main = get_middleware(replace(context, role="main"))

        assert all(left is not right for left, right in zip(first, second, strict=True))
        assert first[3] is not main[3]

    def test_role_outside_the_profile_is_rejected(self):
        with pytest.raises(ValueError, match="coder"):
            get_middleware(middleware_context("coder", SimpleNamespace(), intent="plan"))

    def test_unbound_session_keeps_repository_tools_hidden(self):
        context = middleware_context(
            "main", SimpleNamespace(), settings=Settings(_env_file=None, context_summary_enabled=False),
        )
        context = replace(context, runtime=SandboxRuntime(None, SimpleNamespace()))
        stack = get_middleware(context)
        assert context.needs_repository
        assert {"execute", "read_file"} <= stack[3]._policy.hidden_tools
        assert "create_pr" not in stack[3]._policy.hidden_tools
        assert any(type(item).__name__ == "WorkTaskBindingMiddleware" for item in stack)
        assert stack[3]._policy.write_roots == ()
        memory = next(item for item in stack if type(item).__name__ == "MemoryMiddleware")
        assert memory._dynamic is True

    def test_skill_creator_without_workspace_only_uses_session_skill_paths(self):
        context = middleware_context(
            "main", SimpleNamespace(), intent="skill-manager",
            settings=Settings(_env_file=None, context_summary_enabled=False),
        )
        context = replace(context, runtime=SandboxRuntime(None, SimpleNamespace()))
        stack = get_middleware(context)
        assert not context.needs_repository
        assert context.skill_role is None
        boundary = stack[3]
        assert boundary._approval is None and boundary._safety is None
        assert boundary._policy.write_roots == (draft_root(context.session.public_id),)
        assert boundary._policy.read_roots == (import_root(context.session.public_id),)
        assert [type(item).__name__ for item in stack] == [
            "ExecutionAuditMiddleware", "ToolCallLimitMiddleware", "ToolBudgetMiddleware",
            "BoundaryMiddleware", "ReadGuardMiddleware", "DelegationGateMiddleware",
            "LoopGuardMiddleware", "ToolCallIdMiddleware", "PromptContextMiddleware",
            "PIIMiddleware", "RedactionMiddleware", "SkillToolValidationMiddleware",
            "ModelRedactionMiddleware", "SkillSyncMiddleware", "HistoryRepairMiddleware",
            "TodoBindingMiddleware", "ReasoningHistoryMiddleware",
            "StreamUsageMiddleware", "ExecutionModelAuditMiddleware", "LoggingMiddleware",
            "ModelRetryMiddleware",
        ]

    def test_shared_services_resolve_fallback_per_role_and_user(self):
        lookup = Mock(return_value=None)
        context = middleware_context("main", SimpleNamespace(), fallback_model_for=lookup)
        get_middleware(context)
        get_middleware(replace(context, role="coder", session=replace(context.session, user_id=42)))
        assert [call.args for call in lookup.call_args_list] == [(ORCHESTRATE_FORM, context.session.user_id), ("coder", 42)]

    def test_default_provider_builds_fresh_instances(self):
        class Probe(AgentMiddleware, MiddlewareProvider):
            pass

        context = middleware_context("main", SimpleNamespace())
        assert Probe.should_load(context)
        assert Probe.build(context) is not Probe.build(context)

    @pytest.mark.parametrize("intent", ["coding", "skill-manager"])
    def test_disabled_providers_skip_factories(self, monkeypatch, intent):
        memory, summary = Mock(), Mock()
        monkeypatch.setattr(adapters, "build_memory_middleware", memory)
        monkeypatch.setattr(adapters, "build_summarization", summary)
        context = middleware_context(
            "main", SimpleNamespace(), intent=intent,
            settings=Settings(_env_file=None, context_summary_enabled=False),
        )
        get_middleware(replace(context, runtime=SandboxRuntime(None, SimpleNamespace())))
        if intent == "coding":
            memory.assert_called_once()
        else:
            memory.assert_not_called()
        summary.assert_not_called()

    def test_adapters_preserve_limits_retry_behavior_and_role_logging(self):
        context = middleware_context(
            "coder", SimpleNamespace(),
            settings=Settings(
                _env_file=None, agent_tool_call_limit=17, log_tool_arg_max=123,
                log_tool_result_max=456, log_delegation_result_max=789,
            ),
        )
        stack = get_middleware(context)
        limit, retry = stack[1], stack[-1]
        assert (limit.run_limit, limit.exit_behavior) == (17, "end")
        assert (retry.max_retries, retry.on_failure) == (3, "error")
        assert retry.retry_on is is_retryable_model_error
        log = next(item for item in stack if isinstance(item, LoggingMiddleware))
        assert log.agent == "coder"
        assert (log.arg_limit, log.result_limit, log.delegation_result_limit) == (123, 456, 789)

    @pytest.mark.parametrize("from_coding", [False, True])
    async def test_qa_reads_all_session_workspaces_without_selecting_a_task(self, monkeypatch, from_coding):
        monkeypatch.setattr(manager_module, "build_agent", lambda **kwargs: kwargs)
        settings = Settings(_env_file=None, context_summary_enabled=False, sandbox_project_dir="/session/project")
        manager = manager_module.SessionManager(
            settings=settings, model_for=lambda role, user_id: SimpleNamespace(),
            fallback_for=lambda role, user_id: None, web_search_tool=_fake("web_search_tool"),
            store=None, checkpointer=None, database=Mock(),
        )
        context = middleware_context("main", SimpleNamespace(), intent="qa", settings=settings)
        session = context.session
        first = replace(session.target_binding, id=17, repository_id=2)
        session.set_repositories((first, replace(first, id=18, repository_id=3, name="other")))
        sandbox = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(stdout="ok", stderr="", exit_code=0)))
        original = "/session/project/plans/plan-84/repo-2" if from_coding else None
        backend = build_composite_backend(OpenSandboxBackend(sandbox, cwd=original), None)
        runtime = SandboxRuntime(sandbox, backend)
        if from_coding:
            session = session.for_repository(17)
            task = replace(context.runtime.task, repo_dir=original, session_repo_id=17)
            runtime = replace(context.runtime, sandbox=sandbox, backend=backend, task=task)

        qa = manager.get_agent(runtime, session, profiles_module.profile_for("qa"))
        tools = {tool.name: tool for tool in qa["tools"]}
        assert {"handoffTask", "listPlanRepositories", "execute"} <= tools.keys()
        assert not {"openWorkTask", "sync_repo_code", "getActiveWorkTask"} & tools.keys()
        listing = json.loads(await tools["listPlanRepositories"].ainvoke({}))["repositories"]
        assert [(r["session_repo_id"], r["repository_id"], r["checkout_subdir"]) for r in listing] == [
            (17, 2, "repos/repo-2"), (18, 3, "repos/repo-3"),
        ]
        prompt = qa["system_prompt"]
        assert "/session/project/" in prompt and "openWorkTask" not in prompt
        assert "唯一可写" not in prompt and "sync_repo_code" not in prompt
        boundary = next(item for item in qa["middleware"] if isinstance(item, BoundaryMiddleware))
        policy = boundary._policy
        assert policy.execution_cwd == policy.project_root == boundary._approval.repo_dir == "/session/project"
        for directory in ("repos/repo-2", "repos/repo-3", "plans/plan-84/repo-2", "pulls/repo-2/pr-39"):
            path = f"/session/project/{directory}"
            for name in ("ls", "grep", "glob", "read_file"):
                assert policy.check_tool(name, {"path": path, "file_path": f"{path}/file"}) is None
            assert policy.check_tool("execute", {"command": f"git -C {path} status"}) is None
            assert policy.check_tool("execute", {"command": f"echo x > {directory}/file"})
            for name in ("write_file", "edit_file"):
                assert policy.check_tool(name, {"file_path": f"{path}/file"})

        await qa["backend"].aexecute("pwd")
        assert sandbox.run.await_args.kwargs["cwd"] == "/session/project"
        await runtime.backend.aexecute("pwd")
        assert sandbox.run.await_args.kwargs.get("cwd") == original
        assert session.target_binding == (first if from_coding else None)

    async def test_manager_uses_one_independent_skill_catalog_per_role(self, monkeypatch):
        import deepagents.middleware.skills as skills_module

        from tests.turn_context import turn_context

        async def no_filesystem_skills(_backend, _source_path):
            return [], None

        monkeypatch.setattr(skills_module, "_alist_skills_with_errors", no_filesystem_skills)

        monkeypatch.setattr(manager_module, "build_agent", lambda **kwargs: kwargs)
        settings = Settings(
            _env_file=None, context_summary_enabled=False, sandbox_skills_dir="/sandbox/custom-skills",
        )
        manager = manager_module.SessionManager(
            settings=settings,
            model_for=lambda role, user_id: SimpleNamespace(),
            fallback_for=lambda role, user_id: None,
            web_search_tool=_fake("web_search_tool"),
            store=None, checkpointer=None, database=None,
        )
        session = single_repo_session("s", 1, REPO)
        runtime = SandboxRuntime(None, SimpleNamespace())
        main = manager.get_agent(runtime, session, profiles_module.profile_for("coding"))
        agents = {ORCHESTRATE_FORM: main, **{spec["name"]: spec for spec in main["subagents"]}}
        assert set(agents) == {ORCHESTRATE_FORM, "planner", "coder", "reviewer"}
        turn = turn_context()
        turn.skills.catalog = {name: [{"name": f"{name}-only"}] for name in agents}
        for role, agent in agents.items():
            assert "skills" not in agent
            [catalog] = [item for item in agent["middleware"] if isinstance(item, RoleSkillsMiddleware)]
            assert catalog._role == role
            assert catalog.sources == [settings.sandbox_skills_dir]
            update = await catalog.abefore_agent({}, SimpleNamespace(context=turn), {})
            assert update["skills_metadata"] == [{"name": f"{role}-only"}]


class TestMainTools:
    def test_qa_can_write_analysis_memory_but_no_pr_or_plan_writes(self) -> None:
        names = _main_tools(QA_FORM)

        assert "get_pr_info" in names
        assert "list_pr_comments" in names
        assert "read_repo_memory" in names
        assert "save_repo_memory" in names
        assert "listPlanRepositories" in names
        for name in (
            "sync_repo_code",
            "openWorkTask",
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
