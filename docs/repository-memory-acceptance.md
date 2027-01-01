# 仓库记忆刷新验收清单

对应[刷新设计](repository-memory-design.md)。验收时同时检查用户看到的内容、数据库状态、Git 工作区和刷新日志。一次回复成功不能单独证明发布成功。

## 环境

- 使用独立 PostgreSQL 测试库，准备 Git、POSIX shell、Python 3.11 以上版本和项目测试依赖。Windows 需要 Git Bash。全量测试使用较短的独立临时路径，避免深层沙箱技能文件超过系统路径上限。测试库名以 `_test` 结尾，测试账号可创建 schema。数据库或真实 Git 测试跳过时不得记为通过。
- 若通过 `--basetemp` 指定 pytest 临时目录，请为每次运行生成全新路径。pytest 会清空该目录，不要指定项目目录或复用其他进程的测试目录。
- 在测试连接执行 `SHOW TIME ZONE`，使用 UTC 运行包含审批的联合用例。`test_restart_only_finds_unfinished_checkpoint_approvals` 会检查恢复后的时间是否带 UTC 时区。只配置测试实例，保留业务库和系统时区。
- pytest 使用 `TEST_DATABASE_URL`。Alembic 从应用设置的 `postgres_async_url` 读取连接，单独设置 `TEST_DATABASE_URL` 无法隔离迁移。只在可丢弃的隔离实例中执行升降级，显式配置测试实例的 `POSTGRES_HOST`、`POSTGRES_PORT`、`POSTGRES_USER`、`POSTGRES_PASSWORD` 和 `POSTGRES_DB`，核对实际目标后再执行。
- 交互验收用两个已授权的测试仓库和一条目标分支。准备一个有任务的会话和一个未绑定任务的会话，记录工作树 HEAD、当前分支、未提交改动与任务 ID。使用专用测试数据，勿把密钥或真实仓库内容抄入报告。

## 自动回归

在项目根目录先运行生成图和发布链路专项，再执行全量后端回归。需要复核关联功能时可运行后面的分组命令。以下命令使用已激活的 Python 虚拟环境、默认超时配置和 Windows PowerShell，前端依赖已安装。每组均检查退出码和跳过项。

全量测试中，执行锁和流式缓冲用例还需要 `HARNESS_TEST_REDIS_URL` 指向独立 Redis 测试实例。参考词表用例需要 `HARNESS_TEST_TIKTOKEN_DIR` 指向已验证的本地词表。可在独立环境补跑跳过项，单独记录补跑结果。

```powershell
$memoryTests = git ls-files 'tests/test_memory_*.py' 'tests/test_repository_memory_*.py' 'tests/test_repo_memory_sync.py' 'tests/test_manual_memory.py'
python -m pytest -q -rs @memoryTests tests/test_session_persistence.py
$runDir = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetRandomFileName())
python -m pytest -q -rs tests --basetemp=$runDir
```

关联功能分组命令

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
| `legacy` | 仅把首次全量总时限设为聊天的 120 秒。模型在 `generate` 阶段收到取消，工具报告超时。状态为 `failed`，无正式 SHA、正文或发布通知。同轮再调用复用失败结果 |
| `current` | 首次全量按默认 300 秒执行，聊天仍为 120 秒。分析和出稿均在总时限内完成，发布的 SHA 对应目标提交。状态为 `ready`，仅发送一次 `memory_changed` |

两组结束后均确认 `claim_expires_at` 已清空。计时用于验证取消边界，不能据此估计真实模型的生成耗时。

## 升级与回滚

统一生成图复用现有 PostgreSQL 检查点、Store 和业务表，没有新增 Alembic 迁移。`tests/test_repository_memory_migration.py` 在隔离 schema 中验证历史迁移的升级和回退，包括 `claim_expires_at` 与历史 PR 信息。代码回退无需删除该列。

1. 在空白隔离库并发启动两个 Worker 的 Store 和 Checkpointer，确认索引迁移完成，两个实例能互读，运行时池连接保持事务模式。核对所有 Worker 的业务库、Store、Checkpointer 及日志目录配置。业务库与 Store 分离时也要验证回执补确认。不要输出连接串或凭据。
2. 回退前停止新图调度，等活动刷新完成或失效。保留已发布文件、回执和业务版本。隔离库实测，服务切换前的 `496bd9d` 可读取新图发布的索引和功能详情。早期基线 `5255243` 对文档字段执行严格校验，遇到 `verified_commit` 会拒绝回执。应选择已兼容逐份验证提交的读取版本，避免删除验证信息。
3. 恢复调度前核对检查点协议和生成依据。不兼容的记录不得用于新尝试。禁止清空整个检查点表，避免影响聊天和审批。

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
| 契约身份 | 运行 `test_memory_delivery.py`。规划给出两个契约 slug，出稿只返回编号、正文及来源，顺序打乱后仍能按路径读到正确正文。下一提交的非法空键应在出稿前被拒绝，旧回执不变 |
| 基本信息出稿 | 用 `test_memory_protocol.py` 验证四个键、全空、300 字边界、换行注入、项目地址伪造及混合批次。用 `test_memory_delivery.py` 核对回执和索引中的仓库地址。用 `test_memory_recovery.py` 验证旧签名仅复用合格成果，并纠正旧地址 |
| 必备文档 | 核验 `profile`、`directory`、`overview`、`modules` 四个规划项。缺少必备项、额外身份字段、未知编号、重复键和未提供的来源均不得发布 |
| 批次隔离 | 并发峰值最多 3。一个出稿批次失败后，独立批次继续，依赖其正文的任务标为受阻。下一轮同目标只补缺失或无效批次 |
| 中断接续 | 运行 `test_memory_recovery.py` 和 `test_memory_checkpoint.py`。一个批次落盘、另一批次仍执行时中断。新 Worker 和另一授权会话能接续，过期执行者不能写入或清理新成果 |
| 目标前移 | 用实际 Git 提交验证重新分析。保留有效草稿，失败目标必须处置。若必需的上游正文重写，拒绝复用依赖旧正文的草稿 |
| 待发布恢复 | 在 Store 写入前注入失败，下一轮恢复完整候选时模型调用为零。最终发布仅通知一次，清理失败不重复发布 |
| 模型与预算 | 验证分析、出稿独立补读，按较小的主备窗口控制输入，超限和输出截断均不能发布。每个模型对可重试错误最多重试 3 次，后续请求重新核对熔断状态 |
| 自动纠错 | 用 `test_memory_correction.py` 验证补缺、重复键、非法 JSON、逐轮缩小范围、防止改写、原稿脱敏和输入上限。用 `test_memory_delivery.py` 验证 4 份中 1 份纠错耗尽后只保留 3 份可信正文，无发布、无通知，下一轮只补 1 份并完成发布 |
| 纠错中断与恢复 | 用 `tests/test_memory_recovery.py` 在第二轮纠错等待中取消 Worker，检查 3 份已通过文档的提交、失败编号及已执行次数。重启只请求剩余 1 份，重新获得两次纠错机会。再验证整批解码失败、单份提交失效、旧检查点缺字段及跨提交重新规划 |
| 出稿诊断 | 用 `test_memory_scheduling.py` 核对批次内非首份文档的错误编号、字段和长度限制。用 `test_memory_diagnostics.py` 区分重复键与非法 JSON，确保不泄露模型返回的键或值 |
| 补读容错 | 用 `test_memory_graph.py` 在分析和缺口出稿时请求带生成标记的 `schema.sql`。确认初始材料不包含它，补读返回不可用且不增加证据，随后改读可用文件能完成出稿。引用被排除文件或超出补读预算时不得生成完整候选 |
| 补读诊断 | 用 `test_memory_evidence.py` 核对真实 Git 对象的生成标记、二进制内容和非法编码。确认路径经过校验、检索词未写入日志、结果及耗时可追踪 |
| 进度与日志 | 核验规划前总量未知，复用、恢复和删除不占出稿分母。检查 `memory_progress` 的失败、受阻和发布状态。按刷新 ID 核对 `repository_memory.log` 及轮转文件，无敏感正文，普通业务日志无重复 |
| 审批与通知 | 恢复后重新核验仓库绑定，读取最新正文。同一版本不重复通知。独立 Store 已提交且业务确认中断时，下轮核验回执后只补确认 |
| 面板交互 | 切仓与隐藏时不接受过期结果。跨会话更新后重新激活可见。刷新失败有时效提示，选中文档删除后回到索引 |

## 规划修正与强制重建验收

- 运行 `tests/test_memory_plan_repair.py`，核对多字段诊断、数组下标、动态标识脱敏、补丁路径权限、分组合并、两次上限、完整重提与预算保护。
- 运行 `tests/test_memory_delivery.py`，通过受控模型让同一契约的标题和摘要同时超长，确认一次局部修正后才调度出稿。再让强制重建连续失败，核对检查点只新增脱敏失败摘要，旧发布和正文未变，没有变更通知。
- 真实全量重建前先核对目标仓库、远端分支和旧回执。在授权范围内调用 `refreshRepositoryMemory` 并设置 `force_rebuild=true`。核对 `mode=forced`、`restored=0`，逐项核对规划数量、已生成数量、发布回执、目录、详情及提交。正常规划无需人为触发纠错。实际纠错次数按当前刷新日志统计。

2027-01-01 的首次真实重建定位到一项调用链为 122 字，超过 120 字限制。修正后两个架构保留标识逐个报错，耗尽额度，旧回执及 18 份文档完整。随后在 `9a04ae8` 合并报告这些错误，并在受控测试验证一轮修正全部三项。一次远端分支查询超时未进入生成。使用原配置再次强制重建，主模型调用 15 次，规划首次通过，18 份从头生成，恢复、复用、失败和阻塞均为零。耗时 282.771 秒。独立进程复核发布摘要、关联、主索引和 17 份详情，提交一致，检查点已清理。

## 真实平台同提交恢复验收

1. 在获准刷新的仓库核对会话绑定、目标分支、远端提交和失败检查点。记录已通过文档的身份与验证提交、失败批次及份数。远端已前移时改按跨提交场景验收。
2. 通过正式服务发起一次普通手动刷新，保留原检查点。按同一 `refresh_id` 核对 `restored` 与原合格份数一致，`total` 只统计待补文档，完成时 `completed == total`，失败和阻塞均为零。用回执中的文档逐份比对旧成果。仅记录比对结果。
3. 核对状态为 `ready`，发布指针、回执、索引及每份文档的验证提交一致。用 `intact` 校验摘要和目录，检查契约 slug、文档关联、检查点清理。另开进程通过只读接口检查基本信息的仓库地址，逐份读取托管详情。
4. 按索引结构核对数量。基本信息写入主索引，历史变更与工作决策是独立入口。生成 18 份时，应有 1 个主索引和 17 份托管详情，目录含 17 个托管入口与 2 个独立入口。

2027-01-01 在 `05a6fa2` 上使用真实 Gitee 和主模型验收。恢复 13 份，逐份比对一致。基础批次补齐 4 份，缺口批次补读生成文件得到 `generated_file_excluded` 后继续完成 1 份。耗时 57.276 秒，6 次主模型调用成功，未触发内容纠错。18 份文档和关联均通过校验，4 份契约均有 slug，17 份托管详情全部可读，检查点已清理。纠错次数上限与中断场景由自动回归覆盖。

## 数据核对

在测试实例用以下只读查询核对发布指针及 PR 事实。按平台和仓库筛选本次测试记录，合并与记忆完成时间允许不同。

```sql
SELECT repository_id, base_ref, commit_sha, status, version, refreshed_at, claim_expires_at
FROM repository_memory_states ORDER BY repository_id;

SELECT platform, repo_owner, repo_name, number, source, state, base_ref, merge_commit_sha, merged_at
FROM pull_requests ORDER BY platform, repo_owner, repo_name, number;
```

记录测试环境、Git 提交、迁移版本、用例编号、结果、失败阶段和复测结论。发布到业务环境与实际数据库升级需单独确认。
