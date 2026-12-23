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

    def test_it_can_write_verified_analysis_memory(self) -> None:
        assert "QA 可用文档级 `save_repo_memory`" in QA_AGENT_PROMPT
        assert "包括 `gaps` 和 `risks`" in QA_AGENT_PROMPT
        assert "不能写 `decision`" in QA_AGENT_PROMPT
        assert "写回不归问答轮" not in QA_AGENT_PROMPT
        assert "这一轮唯一的一处写入" not in QA_AGENT_PROMPT

    def test_requirement_discussion_belongs_to_this_form(self) -> None:
        assert "需求澄清" in QA_AGENT_PROMPT
        assert "按以下步骤澄清" in QA_AGENT_PROMPT


class TestPlan:
    def test_plan_owns_discussion_design_and_plan_crud(self) -> None:
        assert "你是独立的方案智能体 Plan，直接与用户对话" in PLAN_AGENT_PROMPT
        for tool in ("getPlanReference", "get_plan", "create_plan", "getExecutionEnvironment"):
            assert tool in PLAN_AGENT_PROMPT
        assert "`deletePlan(plan_id)`，根据确认弹窗的实际结果汇报" in PLAN_AGENT_PROMPT
        assert "确认实施 #编号" in PLAN_AGENT_PROMPT
        for obsolete in ("storePlan", "updatePlanSteps", "handoffTask", "委派 `planner`"):
            assert obsolete not in PLAN_AGENT_PROMPT

    def test_planning_forms_write_verified_memory_and_describe_their_own_work(self) -> None:
        for prompt in (PLAN_AGENT_PROMPT, PLANNER_PROMPT):
            assert "`save_repo_memory(kind=...)`" in prompt
            assert "仓库文件" in prompt and "只读" in prompt
            assert re.search(r"\b(?:coding|coder|reviewer)\b|主控|子智能体", prompt, re.IGNORECASE) is None
        assert "最终回复直接写简短摘要" in PLANNER_PROMPT
        assert "本轮仓库只读" in PLAN_AGENT_PROMPT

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

    def test_first_plan_saves_verified_repo_memory_before_design(self) -> None:
        for prompt in (PLAN_AGENT_PROMPT, PLANNER_PROMPT):
            method = prompt.split("## 工作流程\n", 1)[1]
            memory_step = method.split("\n2. ", 1)[0]
            assert "主索引缺失或没有已验证的仓库事实" in memory_step
            assert memory_step.index("`repo-bootstrap-analysis`") < memory_step.index(
                "`save_repo_memory(kind=...)`"
            )
            assert all(f"`{kind}`" in memory_step for kind in ("profile", "directory", "architecture"))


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
        assert "recordTaskSubmission" in CODING_PROMPT
        assert "合并本次和此前提交的内容" in CODING_PROMPT

    def test_pr_creation_follows_delivery_intent_and_review_status(self) -> None:
        assert "默认停在待验收" in CODING_PROMPT
        assert "`create_pr(task_id=..., title=..., body=...)`" in CODING_PROMPT

    def test_memory_writeback_is_limited_to_code_changing_forms(self) -> None:
        assert "save_repo_memory" in CODING_PROMPT
        assert "经过代码验证、值得复用的仓库事实" in PLAN_AGENT_PROMPT

    def test_confirmed_failed_plan_restarts_without_a_second_confirmation(self) -> None:
        duties = CODING_PROMPT.split("## 你的职责\n", 1)[1].split("\n## ", 1)[0]
        implementation = duties.split("- **处理实施阻塞**", 1)[0]
        assert "`openWorkTask`" in implementation
        assert '`operation="execute"`' in implementation
        assert "重置失败步骤，沿用原编号" in implementation
        assert "允许，继续" in implementation
        assert "本轮改用 execute" in implementation
        assert "自动进入 executing，再派 Coder" in implementation

        from ai_coding_harness.tools.work_task import OpenWorkTaskArgs

        operation = OpenWorkTaskArgs.model_json_schema()["properties"]["operation"]["description"]
        assert "重试 failed 方案用 execute" in operation
        assert "resume 仅续跑未失败的方案" in operation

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
        assert "修正回到 pending 后" in blockers
        assert "沿用原编号和已有授权" in blockers
        assert "从实施入口绑定原工作区" in blockers
        assert "resetPlanStatus" not in blockers
        assert "**环境前置条件缺失**" in blockers and "等用户选择" in blockers

    def test_pr_merge_stays_manual(self) -> None:
        assert "PR 的合并由人工" in MAIN_AGENT_PROMPT or "合并由人工" in MAIN_AGENT_PROMPT


class TestReviewer:
    def test_reviewer_is_diff_first_and_read_only_for_code(self) -> None:
        assert "先看 diff" in REVIEWER_PROMPT
        assert "不改代码" in REVIEWER_PROMPT
        assert "由主控按授权决定是否发布评论" in REVIEWER_PROMPT
        assert "save_review" in REVIEWER_PROMPT
        assert '`stage="local"`' in REVIEWER_PROMPT
        assert '`stage="pr"`' in REVIEWER_PROMPT

    def test_reviewer_does_not_receive_memory(self) -> None:
        assert "本轮不注入仓库记忆" in REVIEWER_PROMPT


class TestQA:
    def test_qa_locates_existing_workspaces_and_can_write_analysis_memory(self) -> None:
        assert "openWorkTask" not in QA_AGENT_PROMPT
        assert "listPlanRepositories" in QA_AGENT_PROMPT
        assert "plans/plan-<plan_id>/repo-<repository_id>" in QA_AGENT_PROMPT
        assert "pulls/repo-<repository_id>/pr-<pr_number>" in QA_AGENT_PROMPT
        assert "不要凭默认分支缺少文件推断改动丢失" in QA_AGENT_PROMPT
        assert 'handoffTask(target_intent="coding")' in QA_AGENT_PROMPT
        assert "QA 可用文档级 `save_repo_memory`" in QA_AGENT_PROMPT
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
        assert "`docs/<主题>` 分支" in CODER_PROMPT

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

    def test_memory_rules_are_split_between_stable_rules_and_turn_payload(self) -> None:
        assert "save_repo_memory(kind=...)" in CODING_PROMPT
        assert 'kind="gaps"' in CODING_PROMPT
        assert 'kind="risks"' in CODING_PROMPT
        assert 'kind="feature"' in CODING_PROMPT


class TestCapabilityExit:
    def test_all_main_forms_point_to_handoff(self) -> None:
        for prompt in (QA_AGENT_PROMPT, MAIN_AGENT_PROMPT):
            assert "handoffTask" in prompt
            assert "先确认真的缺能力" in prompt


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
