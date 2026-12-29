"""提示词行为契约：三种主控形态与三个子智能体。"""

from __future__ import annotations

import re

from ai_coding_harness.agent.profiles import SKILL_CREATOR_FORM
from ai_coding_harness.agent.prompts import (
    CODER_PROMPT,
    MAIN_AGENT_PROMPT,
    PLAN_AGENT_PROMPT,
    PLANNER_PROMPT,
    QA_AGENT_PROMPT,
    REVIEWER_PROMPT,
    build_main_prompt,
)
from ai_coding_harness.constants import paths

CODING_PROMPT = build_main_prompt("https://gitee.com/o/r.git")


def test_coder_commits_each_step_and_review_fix_and_checks_remaining_changes():
    for text in ("方案每完成一个步骤", "Review 每完成一项实际修复", "再回写 done、commit_sha",
                 "问题编号与 commit SHA", "git status --short", "不使用 `git add .`",
                 "系统负责创建任务分支并登记初始基线", "续跑任务不重新创建分支"):
        assert text in CODER_PROMPT
    assert "禁止为补记重复提交或推送" in CODING_PROMPT
    assert "同一模块的几条问题一起改完" not in CODER_PROMPT


def test_skill_creator_reuses_the_sandbox_rules_from_coder() -> None:
    prompt = build_main_prompt(
        "https://gitee.com/o/r.git", form=SKILL_CREATOR_FORM, session_id="test-session"
    )
    creator_rules = prompt.split("## 沙箱规则\n", 1)[1].split("\n## ", 1)[0].strip()
    coder_rules = CODER_PROMPT.split("## 沙箱规则\n", 1)[1].split("\n## ", 1)[0].strip()

    assert creator_rules == coder_rules
    assert "## 仓库记忆文件规则" not in prompt
    assert "平台指南和参考资料只读" in prompt
    assert "INDEX.md" not in prompt
    assert "load_skill_creator_guide" in prompt
    for section in ("description", "references", "test-cases", "specification"):
        assert f"| `{section}` |" in prompt
    assert paths.SKILL_CREATOR_DRAFTS_DIR in prompt
    assert paths.SKILL_CREATOR_IMPORTS_DIR in prompt


def test_only_skill_creator_includes_core_authoring_rules() -> None:
    prompt = build_main_prompt("https://gitee.com/o/r.git", form=SKILL_CREATOR_FORM)
    heading = "## Skill 的目录结构和正文规范"
    assert prompt.count(heading) == 1
    assert "YAML frontmatter" in prompt
    assert 'load_skill_creator_guide(section="specification")' in prompt
    for other in (CODING_PROMPT, PLAN_AGENT_PROMPT, QA_AGENT_PROMPT, CODER_PROMPT, PLANNER_PROMPT, REVIEWER_PROMPT):
        assert heading not in other


class TestQa:
    def test_it_merges_lookup_explanation_and_diagnosis(self) -> None:
        assert "问答、解释与排查" in QA_AGENT_PROMPT
        assert "分析、解释与排查" in QA_AGENT_PROMPT
        assert "本轮提供的技能目录和适用场景" in QA_AGENT_PROMPT

    def test_it_can_run_verification_but_cannot_change_code(self) -> None:
        assert "可以执行验证" in QA_AGENT_PROMPT
        assert "不许改任务代码" in QA_AGENT_PROMPT
        assert "`sync_repo_code`" not in QA_AGENT_PROMPT
        assert "`git add`" in QA_AGENT_PROMPT
        assert "`git commit`" in QA_AGENT_PROMPT

    def test_qa_only_reads_published_memory(self) -> None:
        assert "仓库记忆只读" in QA_AGENT_PROMPT
        assert "save_repo_memory" not in QA_AGENT_PROMPT
        assert "明确要求刷新时交接" in QA_AGENT_PROMPT

    def test_requirement_discussion_is_forwarded_to_plan(self) -> None:
        assert 'handoffTask(target_intent="plan")' in QA_AGENT_PROMPT
        assert "新需求澄清和独立新 Bug 修复规划交 Plan" in QA_AGENT_PROMPT
        assert "## 需求澄清" not in QA_AGENT_PROMPT
        assert "不要求用户复述特定口令" in QA_AGENT_PROMPT

    def test_platform_diagnostics_stay_in_qa_and_project_faults_go_to_coding(self) -> None:
        boundary = QA_AGENT_PROMPT.split("## 能力边界", 1)[1].split("\n## ", 1)[0]
        assert "目标业务项目接口 500、运行异常或构建失败的定位" in boundary
        assert 'handoffTask(target_intent="coding")' in boundary
        assert "平台 Agent 为什么没调用工具、没领取步骤、中断或 Token 使用" in boundary
        retrieval = QA_AGENT_PROMPT.split("## 检索纪律", 1)[1].split("\n## ", 1)[0]
        assert "只在临时副本验证" in retrieval
        assert "不构建、不启动服务、不跑测试" not in retrieval


class TestPlan:
    def test_plan_owns_discussion_design_and_plan_crud(self) -> None:
        assert "你是独立的方案智能体 Plan，直接与用户对话" in PLAN_AGENT_PROMPT
        for tool in ("getPlanReference", "get_plan", "create_plan", "getExecutionEnvironment"):
            assert tool in PLAN_AGENT_PROMPT
        assert "`deletePlan(plan_id)`，根据确认弹窗的实际结果汇报" in PLAN_AGENT_PROMPT
        assert "确认实施 #编号" in PLAN_AGENT_PROMPT
        for obsolete in ("storePlan", "updatePlanSteps", "handoffTask", "委派 `planner`"):
            assert obsolete not in PLAN_AGENT_PROMPT

    def test_planning_forms_read_published_memory_and_preserve_readonly_scope(self) -> None:
        for prompt in (PLAN_AGENT_PROMPT, PLANNER_PROMPT):
            assert "save_repo_memory" not in prompt
            assert "仓库记忆只读" in prompt
            assert "仓库文件" in prompt and "只读" in prompt
            assert re.search(r"\b(?:coding|coder|reviewer)\b", prompt, re.IGNORECASE) is None
            assert "handoffTask" not in prompt
        assert "最终回复直接写简短摘要" in PLANNER_PROMPT
        assert "本轮仓库只读" in PLAN_AGENT_PROMPT

    def test_planning_forms_clarify_requirements_without_execution_consent(self) -> None:
        for prompt in (PLAN_AGENT_PROMPT, PLANNER_PROMPT):
            section = prompt.split("## 需求澄清\n", 1)[1].split("\n## ", 1)[0]
            assert "新需求、补充或变更需求、独立新 Bug 的修复规划" in section
            assert "一次最多提出三个" in section
            assert "不自动获得实施授权" in section
            assert "用户确认方案并授权实施前保持仓库只读" in section
        assert "直接与用户对话" in PLAN_AGENT_PROMPT
        assert "待确认事项交回主控统一向用户询问" in PLANNER_PROMPT

    def test_plan_revision_keeps_identity_and_respects_replacement_consent(self) -> None:
        for prompt in (PLAN_AGENT_PROMPT, PLANNER_PROMPT):
            assert "create_plan(plan_id, ...)" in prompt
            assert "executing" in prompt and "仍可重试" in prompt
            assert "禁止自行新建或替代原方案" in prompt
            assert "替代需要用户在弹窗确认" in prompt
        assert "验收标准错误" in CODER_PROMPT and "requires_replan=true" in CODER_PROMPT

    def test_planner_and_plan_share_the_method(self) -> None:
        for prompt in (PLAN_AGENT_PROMPT, PLANNER_PROMPT):
            assert "先看仓库记忆" in prompt
            assert "禁止通读仓库" in prompt
            assert "每个步骤交付一个可验收的成果" in prompt
            assert "直接依赖 depends_on" in prompt
            assert "`create_plan`" in prompt
            assert '`updatePlanStatus(plan_id, action="publish")`' in prompt
            assert "本地审查与交付准备" not in prompt
            assert "提交 PR」步骤" not in prompt
            assert "默认方案在本地审查后结束" not in prompt
            assert "用户已明确交付边界" not in prompt

    def test_revision_tools_are_described_in_the_existing_plan_section(self) -> None:
        for prompt, heading in (
            (PLAN_AGENT_PROMPT, "管理已有方案"),
            (PLANNER_PROMPT, "维护已有方案"),
        ):
            before, body = prompt.split(f"## {heading}\n", 1)
            section, after = body.split("\n## ", 1)
            assert "`create_plan(plan_id, ...)`" in section
            assert "失败步骤回到 pending" in section
            assert "revisePlan" not in before + section + after

    def test_first_plan_uses_platform_memory_without_duplicate_initialization(self) -> None:
        for prompt in (PLAN_AGENT_PROMPT, PLANNER_PROMPT):
            method = prompt.split("## 工作流程\n", 1)[1]
            memory_step = method.split("\n2. ", 1)[0]
            assert "系统首次使用时初始化" in memory_step
            assert "直接按需核验代码" in memory_step
            assert "save_repo_memory" not in memory_step


class TestCoding:
    def test_orchestrator_dispatches_instead_of_editing(self) -> None:
        assert "所有工作区和 Git 写操作都用 `task` 交给 `coder`" in MAIN_AGENT_PROMPT
        assert "`write_todos` 更新清单，再通过 `task` 派发 `reviewer`" in MAIN_AGENT_PROMPT
        assert "等用户确认首次发布的方案并授权实施后再派发" in CODING_PROMPT
        assert "## 你的职责" in CODING_PROMPT
        assert "编码形态工作流程" not in CODING_PROMPT
        assert "按 A 执行" not in CODING_PROMPT
        assert "按 C 直做" not in CODING_PROMPT

    def test_pure_docs_skip_planner_and_default_review(self) -> None:
        assert "纯文档修改和目标明确的纯 Git 操作在绑定任务、写清单后直接派发" in CODING_PROMPT
        assert "纯文档修改无需查询或制定方案" in CODING_PROMPT
        assert "纯文档默认直接验收" in CODING_PROMPT

    def test_code_task_and_submissions_are_durable(self) -> None:
        assert "openWorkTask" in CODING_PROMPT
        assert "recordTaskSubmission" not in CODING_PROMPT
        assert "系统自动登记 Git 提交及推送" in CODING_PROMPT

    def test_pr_creation_follows_delivery_intent_and_review_status(self) -> None:
        assert "默认停在待验收" in CODING_PROMPT
        assert "`create_pr(task_id=..., title=..., body=...)`" in CODING_PROMPT

    def test_only_coding_can_request_a_refresh(self) -> None:
        assert "refreshRepositoryMemory" in CODING_PROMPT
        assert "force_rebuild=true" in CODING_PROMPT
        assert "优先增量更新" in CODING_PROMPT
        for prompt in (QA_AGENT_PROMPT, PLAN_AGENT_PROMPT, CODER_PROMPT, PLANNER_PROMPT, REVIEWER_PROMPT):
            assert "refreshRepositoryMemory" not in prompt

    def test_confirmed_failed_plan_restarts_without_a_second_confirmation(self) -> None:
        duties = CODING_PROMPT.split("## 你的职责\n", 1)[1].split("\n## ", 1)[0]
        implementation = duties.split("- **处理实施阻塞**", 1)[0]
        assert 'openWorkTask(target={"plan_id":' in implementation
        assert "updatePlanStatus" not in implementation and "首次领取步骤" in implementation
        assert "startTaskWork" not in implementation and "保留已完成步骤" in implementation
        from ai_coding_harness.tools.work_task import OpenWorkTaskArgs

        assert set(OpenWorkTaskArgs.model_json_schema()["properties"]) == {"target"}

    def test_coding_passes_the_plan_reference_and_reads_only_content(self) -> None:
        assert '`get_plan(plan_id, key="content")`' in CODING_PROMPT
        assert "由 Coder 读取步骤" in CODING_PROMPT

    def test_coding_resumes_revised_plan_without_confirmation(self) -> None:
        duties = CODING_PROMPT.split("## 你的职责\n", 1)[1].split("\n## ", 1)[0]
        _, blockers = duties.split("- **处理实施阻塞**", 1)
        blockers = blockers.split("- **绑定本轮任务和工作区**", 1)[0]
        assert "confirmRevisedPlan" not in duties
        assert "用 `create_plan` 按原编号修正" in blockers
        assert "修正后仍为 executing" in blockers
        assert "等用户确认新版本" in blockers
        assert "等用户授权重试" in blockers
        assert "startTaskWork" not in blockers
        assert "resetPlanStatus" not in blockers
        assert "**环境前置条件缺失**" in blockers and "等用户选择" in blockers

    def test_pr_merge_stays_manual(self) -> None:
        assert "PR 的合并由人工" in MAIN_AGENT_PROMPT or "合并由人工" in MAIN_AGENT_PROMPT


class TestReviewer:
    def test_reviewer_is_diff_first_and_read_only_for_code(self) -> None:
        assert "先看 diff" in REVIEWER_PROMPT
        assert "不改代码" in REVIEWER_PROMPT
        assert "由主控按授权决定是否发布评论" in REVIEWER_PROMPT
        assert "prepare_local_review" in REVIEWER_PROMPT
        assert "base_sha、head_sha" in REVIEWER_PROMPT
        assert "save_review" in REVIEWER_PROMPT
        assert '`stage="local"`' in REVIEWER_PROMPT
        assert '`stage="pr"`' in REVIEWER_PROMPT

    def test_reviewer_does_not_receive_memory(self) -> None:
        assert "本轮不注入仓库记忆" in REVIEWER_PROMPT


class TestQA:
    def test_qa_locates_existing_workspaces_and_can_write_analysis_memory(self) -> None:
        assert "openWorkTask" not in QA_AGENT_PROMPT
        assert "listPlanRepositories" in QA_AGENT_PROMPT
        assert "plans/plan-" not in QA_AGENT_PROMPT and "pulls/repo-" not in QA_AGENT_PROMPT
        for rule in ("getWorkTask", "tasks/<task_id>/<repository_id>", "不默认选择最近", "先询问用户",
                     "active、merged、closed", "不以基础副本替代", "未跟踪", "HEAD", "分次读取"):
            assert rule in QA_AGENT_PROMPT
        assert "不要凭默认分支缺少文件推断改动丢失" in QA_AGENT_PROMPT
        assert 'handoffTask(target_intent="coding")' in QA_AGENT_PROMPT
        assert "仓库记忆只读" in QA_AGENT_PROMPT
        assert "写回不归问答轮" not in QA_AGENT_PROMPT


class TestCoder:
    def test_coder_recovers_before_escalating_actionable_blockers(self) -> None:
        recovery = CODER_PROMPT.split("## 需求一致性与异常自愈", 1)[1].split("\n## ", 1)[0]
        assert "先定位原因" in recovery and "修复并复验" in recovery
        for blocker in ("方案与仓库现状冲突", "环境前置条件缺失", "授权待确认"):
            assert f"**{blocker}**" in recovery
        assert "已尝试的自愈动作" in recovery
        assert "**授权待确认**" in CODING_PROMPT

    def test_coder_gets_the_implementation_method(self) -> None:
        assert "编写与测试时使用适用技能" in CODER_PROMPT
        assert "测试" in CODER_PROMPT
        assert "PR 创建、评论和关闭由主控负责" in CODER_PROMPT
        assert "`create_pr` 不在你的工具里" in CODER_PROMPT
        assert "commit + push" in CODER_PROMPT
        assert "task_id" in CODER_PROMPT

    def test_pr_fix_flow_uses_existing_branch(self) -> None:
        assert "工作流程 B：修复已有 PR" in CODER_PROMPT
        assert "不新建分支、不新建 PR" in CODER_PROMPT

    def test_pure_docs_have_a_direct_workflow(self) -> None:
        assert "工作流程 C：纯文档直做" in CODER_PROMPT
        assert "不调用 `get_plan`" in CODER_PROMPT
        assert "不得修改源码、测试、配置、依赖或构建文件" in CODER_PROMPT
        assert "文档任务沿用系统登记的工作区和任务分支" in CODER_PROMPT
        assert "/tasks/<task_id>/<repository_id>" in CODER_PROMPT
        for obsolete in ("docs/<主题>", "不存在就 clone", "先 fetch 更新该远端分支"):
            assert obsolete not in CODER_PROMPT

    def test_git_only_operations_have_an_authorized_direct_path(self) -> None:
        assert "其它仓库操作" in CODER_PROMPT
        assert "无需取方案或回写方案步骤" in CODER_PROMPT
        assert "仅在派发同时授权提交和推送时执行 commit + push" in CODER_PROMPT
        assert "绑定任务、写清单后直接派发" in CODING_PROMPT

    def test_coder_selects_the_workflow_and_reports_milestones(self) -> None:
        assert "## 选择执行方式" in CODER_PROMPT
        assert "A：实施已确认的技术方案" in CODER_PROMPT
        assert "B：修复已有 PR 中指定的审查问题" in CODER_PROMPT
        assert "C：执行纯文档修改" in CODER_PROMPT
        assert '`get_plan(plan_id, key="content")`' in MAIN_AGENT_PROMPT
        assert '`get_plan(plan_id, key="steps")`' in CODER_PROMPT
        assert '`get_plan(plan_id, key="steps", step_id=step_id)`' in CODER_PROMPT
        assert '`recordPlanStep(status="running")` 领取' in CODER_PROMPT
        assert '`recordPlanStep(status="resume")` 恢复令牌并继续原尝试' in CODER_PROMPT
        assert "方案整体状态与交付动作由主 Agent" in CODER_PROMPT
        assert "不跳步、不合并、不擅自改序" not in CODER_PROMPT
        assert "一项对应方案的一步" not in CODER_PROMPT


class TestIntentDirectives:
    def test_no_dynamic_intent_label_is_added_to_the_static_prompt(self) -> None:
        for prompt in (QA_AGENT_PROMPT, PLAN_AGENT_PROMPT, CODING_PROMPT):
            assert "本轮意图：" not in prompt

    def test_orchestrator_has_no_duplicate_direct_handling_section(self) -> None:
        assert "### 职责二：直接处理" not in MAIN_AGENT_PROMPT
        assert "仓库代码类问答" not in MAIN_AGENT_PROMPT
        assert "通用问题（非代码相关）" not in MAIN_AGENT_PROMPT

    def test_orchestrator_points_misrouted_readonly_work_to_qa(self) -> None:
        assert '`handoffTask(target_intent="qa")` 交给 QA' in MAIN_AGENT_PROMPT

    def test_coding_diagnoses_project_faults_without_requiring_a_new_code_task(self) -> None:
        duties = MAIN_AGENT_PROMPT.split("## 你的职责\n", 1)[1]
        diagnosis = duties.split("- **确认实施条件**", 1)[0]
        assert "单次诊断无需新建代码任务" in diagnosis
        assert "诊断后报告，不派 Coder 修改" in diagnosis
        assert 'prepareTaskRepository' not in diagnosis
        assert "验证不代表已授权实施" in diagnosis
        assert "独立新 Bug" in diagnosis and "交给 Plan 制定修复方案" in diagnosis
        assert "原任务目标及验收范围内的回归缺陷" in diagnosis

    def test_coding_routes_new_scope_to_plan_and_retains_authorized_regressions(self) -> None:
        duties = MAIN_AGENT_PROMPT.split("## 你的职责\n", 1)[1]
        assert 'handoffTask(target_intent="plan")' in duties
        assert "新增业务行为或改变验收标准时，先修订并取得确认" in duties
        assert "新功能和独立新 Bug 必须绑定已确认方案" in duties
        assert "需求讨论、仓库问答或通用解释用" not in duties
        assert "不设置诊断模式、执行模式或模式切换状态" in MAIN_AGENT_PROMPT

    def test_review_repair_reuses_the_task_workspace_even_after_pr_creation(self) -> None:
        assert '修复审查问题时另传 review_id' not in MAIN_AGENT_PROMPT
        assert "由系统根据 task_id 复用任务已有工作区" in MAIN_AGENT_PROMPT
        assert "PR 关联不改变任务的工作区归属" in MAIN_AGENT_PROMPT
        assert "真实 PR 继续按 PR 编号绑定" not in MAIN_AGENT_PROMPT
        for prompt in (MAIN_AGENT_PROMPT, CODER_PROMPT):
            assert "仍存在、已解决、实现变化、不适用、无法确认" in prompt
            assert "不强制完整重审" in prompt
            assert "新版全量审查" in prompt

    def test_memory_rules_are_split_between_stable_rules_and_turn_payload(self) -> None:
        assert "save_repo_memory" not in CODING_PROMPT
        assert "多仓且用户未指明目标" in CODING_PROMPT
        assert "无需创建或打开 WorkTask" in CODING_PROMPT
        assert "不把任务分支" in CODING_PROMPT


class TestCapabilityExit:
    def test_all_main_forms_point_to_handoff(self) -> None:
        for prompt in (QA_AGENT_PROMPT, MAIN_AGENT_PROMPT):
            assert "handoffTask" in prompt
            assert "先确认真的缺能力" in prompt

    def test_handoff_carries_target_evidence_and_authorization_without_ping_pong(self) -> None:
        for prompt in (QA_AGENT_PROMPT, MAIN_AGENT_PROMPT):
            section = prompt.split("## 按职责交接", 1)[1].split("\n## ", 1)[0]
            for field in ("用户目标", "证据", "方案/任务/PR 编号", "授权范围", "待确认事项"):
                assert field in section
            assert "交接不新增写入或交付授权" in section
            assert "不再次交接同一请求" in section
            assert "回答需求选项不等于授权实施" in section


class TestReadDiscipline:
    def test_it_lives_in_one_section(self) -> None:
        for prompt in (QA_AGENT_PROMPT, PLAN_AGENT_PROMPT, MAIN_AGENT_PROMPT):
            assert "## 文件读取规则" not in prompt
            assert prompt.count("## 读码纪律（省 token）") == 1

    def test_it_allows_direct_paged_reads_for_known_files(self) -> None:
        assert "已知目标文件且没有合适检索词时" in MAIN_AGENT_PROMPT
        assert "直接从" in MAIN_AGENT_PROMPT
        assert "相关范围分段读" in MAIN_AGENT_PROMPT

    def test_it_blocks_scanning_a_file_through_multiple_offsets(self) -> None:
        assert "用不同 offset 从头扫到尾也算通读" in MAIN_AGENT_PROMPT

    def test_it_keeps_the_hard_per_call_limits(self) -> None:
        assert "`/ai_coding/policies` 必须显式给" in MAIN_AGENT_PROMPT
        assert "≤80 行" in MAIN_AGENT_PROMPT
        assert "`/ai_coding/project` 必须给 `limit` 且 ≤200 行" in MAIN_AGENT_PROMPT

    def test_it_requires_a_conclusion_after_reading(self) -> None:
        assert "读后立即留结论" in MAIN_AGENT_PROMPT
        assert "`<working-note>` / `KEEP:`" in MAIN_AGENT_PROMPT
