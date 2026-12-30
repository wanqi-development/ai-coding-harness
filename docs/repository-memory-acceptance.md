# 仓库记忆刷新验收清单

对应[刷新设计](repository-memory-design.md)。验收时同时检查用户看到的内容、数据库状态、Git 工作区和刷新日志。一次回复成功不能单独证明发布成功。

## 环境

- 使用独立 PostgreSQL 测试库，准备 Git、POSIX shell、Python 3.11 以上版本和项目测试依赖。Windows 需要 Git Bash。测试库名以 `_test` 结尾，测试账号可创建 schema。数据库或真实 Git 测试跳过时不得记为通过。
- 在测试连接执行 `SHOW TIME ZONE`，使用 UTC 运行包含审批的联合用例。`test_restart_only_finds_unfinished_checkpoint_approvals` 会检查恢复后的时间是否带 UTC 时区。只配置测试实例，保留业务库和系统时区。
- pytest 使用 `TEST_DATABASE_URL`。Alembic 从应用设置的 `postgres_async_url` 读取连接，单独设置 `TEST_DATABASE_URL` 无法隔离迁移。只在可丢弃的隔离实例中执行升降级，显式配置测试实例的 `POSTGRES_HOST`、`POSTGRES_PORT`、`POSTGRES_USER`、`POSTGRES_PASSWORD` 和 `POSTGRES_DB`，核对实际目标后再执行。
- 交互验收用两个已授权的测试仓库和一条目标分支。准备一个有任务的会话和一个未绑定任务的会话，记录工作树 HEAD、当前分支、未提交改动与任务 ID。使用专用测试数据，勿把密钥或真实仓库内容抄入报告。

## 自动回归

在项目根目录执行下列四组用例。以下命令使用已激活的 Python 虚拟环境、默认超时配置和 Windows PowerShell，前端依赖已安装。每组均检查退出码和跳过项。

```powershell
python -m pytest -q -rs tests/test_memory_refresh.py tests/test_memory_reconcile.py tests/test_repo_memory_sync.py tests/test_repository_base.py tests/test_work_task_binding.py tests/test_target_scope.py tests/test_work_task_lifecycle.py
python -m pytest -q -rs tests/test_memory_deadline_regression.py tests/test_memory_groups.py tests/test_memory_snapshot.py tests/test_manual_memory.py tests/test_direct_workspace_binding.py tests/test_turn_collector.py tests/test_interrupted_record.py tests/test_turn_pull_sync.py tests/test_repository_memory_read.py tests/test_memory_initialization.py tests/test_memory_timeout.py tests/test_memory_route.py tests/test_repository_memory_migration.py tests/test_repository_memory_state.py tests/test_memory_tool.py tests/test_model_adapters.py tests/test_llm_config.py
python -m pytest -q -rs tests/test_memory_lifecycle.py tests/test_tool_registry.py tests/test_profiles.py tests/test_prompts.py tests/test_pull_requests.py tests/test_pr_workspace.py tests/test_interrupts.py tests/test_git_approvals.py tests/test_resources.py tests/test_workspace_runtime.py tests/test_model_fallback.py
python -m pytest -q -rs tests/test_memory_fallback.py tests/test_circuit.py tests/test_memory_diagnostics.py tests/test_memory_summary_budget.py
python scripts/check_prompts.py
npm.cmd --prefix frontend test
```

`tests/test_memory_refresh.py` 使用本地真实 Git 对象和数据库，模拟 GitHub、Gitee HTTP 响应及模型输出。`tests/test_memory_lifecycle.py` 通过两个会话、两个仓库和 HTTP 面板验证从空态到发布、失败保留旧版、下一轮追赶与去重。远端认证、实际平台的目标分支与 PR 查询和线上模型质量需要在获准的集成环境另验。

## 复现首次全量生成超时

`tests/test_memory_deadline_regression.py` 使用同一份实现，对比旧总时限和新默认值。两组都从没有发布 SHA 的仓库开始，通过 Coding 手动工具调用受控模型。默认仅在生成阶段推进测试事件循环的时钟。下面的独立运行改用实际等待，每组模拟生成耗时 125 秒，串行运行约需 4 分钟。

```powershell
$previous = $env:HARNESS_MEMORY_REALTIME
try {
    $env:HARNESS_MEMORY_REALTIME = '1'
    python -m pytest -q -rs --durations=5 tests/test_memory_deadline_regression.py
} finally {
    $env:HARNESS_MEMORY_REALTIME = $previous
}
```

| 对照组 | 预期结果 |
| --- | --- |
| `legacy` | 仅把首次全量总时限设为聊天的 120 秒。模型在 `generate` 阶段收到取消，工具报告超时。状态为 `failed`，无正式 SHA、正文或通知。同轮再调用复用失败结果 |
| `current` | 首次全量按默认 300 秒执行，聊天仍为 120 秒。模型一次完成，发布的 SHA 对应目标提交。状态为 `ready`，仅发送一次 `memory_changed` |

两组结束后均确认 `claim_expires_at` 已清空。计时用于验证取消边界，不能据此估计真实模型的生成耗时。

## 升级与回滚

1. 在确认目标的空白隔离实例运行 `alembic upgrade head` 并以 `alembic current` 核对版本。本次新增迁移 `c847d3e2a651`，上一版为 `b76de94ac102`。运行本版服务前需要该迁移。
2. 验证 `repository_memory_states.claim_expires_at` 是可空的带时区时间戳。旧记录保留状态、版本及更新时间，到期字段为空时沿用旧回收规则。新领取按原始起点、实际模式总时限及宽限计算，正常结束清空。到期后重新领取，旧执行者不能写入或延长新领取的时限。
3. 仅在无运行中刷新的可丢弃测试实例执行 `alembic downgrade b76de94ac102`，确认到期列移除，随后重新升级并复核。降级丢弃该列的时间值。早期提交驱动迁移 `ea1f57bd6924` 的历史 PR 和任务关联另由 `tests/test_repository_memory_migration.py` 验证。

## 功能验收

| 场景 | 操作与预期 |
| --- | --- |
| 首次打开 | 打开空仓记忆面板并重新读取，保持未初始化，无 Git 拉取和模型调用。对话首次实际需要时初始化 |
| 同一提交 | 远端 SHA 未变且发布完整时普通刷新不生成。同轮已全量生成时强制请求也复用，审批恢复保留记录 |
| 直接推送 | 直接推进目标分支，不创建 PR。下一轮刷新并记录新 SHA，未提交的任务改动不进入记忆 |
| 外部 PR | 合并未登记的外部 PR，下一轮因 SHA 变化刷新，无外部列表扫描。用户指定查询或审查时可以登记，不创建任务 |
| 多仓失败 | 仓库 A 的 PR 查询超时，B 的同步和两仓的记忆检查独立继续。仅相关操作补查 A |
| 历史改写 | 将测试分支改到非祖先提交，从目标快照重建。禁止将任意 PR 的源 SHA 写入发布指针 |
| 发布中断 | 模型失败或发布中断，不提前推进指针。后续能从上次发布追赶或核对完整回执后恢复 |
| 基准冲突 | 使用不同基准的另一用户访问，模型与面板均不展示冲突正文。撤销权限后不泄露仓库内容 |
| 手动核验 | Coding 明确指定授权仓库，无任务也可执行。相同 SHA 校验内容未变时不重复通知，文档变化时发布 |
| 同轮失败 | 同仓后续手动请求包含原失败阶段，强制请求也不重试。下一轮可重新尝试且不继承强制标志。其他仓库不受影响 |
| 手动优先 | 明确且唯一的手动目标跳过轮首自动检查和本轮隐式初始化，等待主控调用。多仓有歧义时不推断目标或强制重建 |
| 分组生成 | 检查超过 600 条候选路径、大文件后段中文、二进制过滤及模型窗口约束。多仓模型峰值不超过 3，分组失败取消其余调用并等待结束，旧版和通知不变 |
| 必备文档 | 小仓和分组全量生成均按 `profile`、`directory`、`overview`、`modules` 字段落位。打乱顺序、漏写或错写 `kind` 和 `slug` 仍写入正确路径。缺少字段、空正文、来源无效或额外文档占用固定路径时拒绝发布 |
| 中间摘要 | 第 6 条证据和工程总览摘要超过 480 字时，预算允许则保留全文。超预算时只截断摘要，保留来源和标识。摘要末尾含敏感信息时仍拒绝，正式文档长度约束不变 |
| 模型降级 | 模拟总览连接失败。主模型只调用一次，备用完成总览与三组文档，只发布一次。下一次增量重新判断路由。检查取材遵守主备较小输入预算 |
| 并行与熔断 | 并行请求保留已成功结果，排队请求在触发降级后直接使用备用。三个主请求连续失败触发共享熔断，备用失败保留旧版，同轮不再生成 |
| 审批与通知 | 恢复后重新核验仓库绑定，读取最新正文。同一版本不重复通知。独立 Store 已提交且业务确认中断时，下轮核验回执后只补确认 |
| 面板交互 | 切仓与隐藏时不接受过期结果。跨会话更新后重新激活可见。刷新失败有时效提示，选中文档删除后回到索引 |

## 数据核对

在测试实例用以下只读查询核对发布指针及 PR 事实。按平台和仓库筛选本次测试记录，合并与记忆完成时间允许不同。

```sql
SELECT repository_id, base_ref, commit_sha, status, version, refreshed_at, claim_expires_at
FROM repository_memory_states ORDER BY repository_id;

SELECT platform, repo_owner, repo_name, number, source, state, base_ref, merge_commit_sha, merged_at
FROM pull_requests ORDER BY platform, repo_owner, repo_name, number;
```

记录测试环境、Git 提交、迁移版本、用例编号、结果、失败阶段和复测结论。发布到业务环境与实际数据库升级需单独确认。
