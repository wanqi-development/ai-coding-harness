# 仓库记忆刷新验收清单

对应[刷新设计](repository-memory-design.md)。验收时同时检查用户看到的内容、数据库状态、Git 工作区和刷新日志。一次回复成功不能单独证明发布成功。

## 环境

- 使用独立 PostgreSQL 测试库，准备 Git、可执行的 POSIX shell 和项目测试依赖。测试库名以 `_test` 结尾，测试账号可创建 schema。数据库或真实 Git 测试跳过时不得记为通过。
- pytest 使用 `TEST_DATABASE_URL`。Alembic 从应用设置的 `postgres_async_url` 读取连接，单独设置 `TEST_DATABASE_URL` 无法隔离迁移。只在可丢弃的隔离实例中执行升降级，显式配置测试实例的 `POSTGRES_HOST`、`POSTGRES_PORT`、`POSTGRES_USER`、`POSTGRES_PASSWORD` 和 `POSTGRES_DB`，核对实际目标后再执行。
- 交互验收用两个已授权的测试仓库和一条目标分支。准备一个有任务的会话和一个未绑定任务的会话，记录工作树 HEAD、当前分支、未提交改动与任务 ID。使用专用测试数据，勿把密钥或真实仓库内容抄入报告。

## 自动回归

在项目根目录执行核心用例。以下命令使用已激活的 Python 虚拟环境和 PowerShell。

```powershell
python -m pytest -q -rs tests/test_repository_memory_migration.py tests/test_repository_memory_state.py tests/test_repository_base.py
python -m pytest -q -rs tests/test_memory_initialization.py tests/test_turn_pull_sync.py tests/test_memory_refresh.py tests/test_manual_memory.py
python -m pytest -q -rs tests/test_repository_memory_read.py tests/test_memory_tool.py tests/test_tool_registry.py tests/test_profiles.py tests/test_prompts.py tests/test_work_task_binding.py tests/test_target_scope.py tests/test_work_task_lifecycle.py
python -m pytest -q -rs tests/test_pull_requests.py tests/test_pr_workspace.py tests/test_interrupts.py tests/test_git_approvals.py tests/test_memory_route.py tests/test_resources.py
python scripts/check_prompts.py
npm --prefix frontend test
```

`tests/test_memory_refresh.py` 使用本地真实 Git 对象和数据库，模拟 GitHub、Gitee HTTP 响应及模型输出。远端认证、实际平台的目标分支与 PR 查询和线上模型质量需要在获准的集成环境另验。

## 升级与回滚

1. 在空白隔离实例运行 `alembic upgrade head` 并以 `alembic current` 核对当前版本。提交驱动刷新迁移为 `ea1f57bd6924`，前一版为 `da7b4e028c36`。
2. 在前一版准备已发布记忆、已登记 PR、仓库、任务和提交。升级后核对原发布分支、SHA、版本、PR 归属、合并事实和任务关联保留，扫描水位与逐 PR 记忆字段已移除。
3. 在可丢弃副本降级到前一版并重新升级。降级只恢复已删除列的结构，无法还原原水位或逐 PR 回执。完整数据恢复依赖升级前备份。

## 功能验收

| 场景 | 操作与预期 |
| --- | --- |
| 首次打开 | 打开空仓记忆面板并重新读取，保持未初始化，无 Git 拉取和模型调用。对话首次实际需要时初始化 |
| 同一提交 | 连续发送新消息，远端 SHA 未变且就绪时不生成。审批恢复和同轮转交不重查 |
| 直接推送 | 直接推进目标分支，不创建 PR。下一轮刷新并记录新 SHA，未提交的任务改动不进入记忆 |
| 外部 PR | 合并未登记的外部 PR，下一轮因 SHA 变化刷新，无外部列表扫描。用户指定查询或审查时可以登记，不创建任务 |
| 多仓失败 | 仓库 A 的 PR 查询超时，B 的同步和两仓的记忆检查独立继续。仅相关操作补查 A |
| 历史改写 | 将测试分支改到非祖先提交，从目标快照重建。禁止将任意 PR 的源 SHA 写入发布指针 |
| 发布中断 | 模型失败或发布中断，不提前推进指针。后续能从上次发布追赶或核对完整回执后恢复 |
| 基准冲突 | 使用不同基准的另一用户访问，模型与面板均不展示冲突正文。撤销权限后不泄露仓库内容 |
| 手动核验 | Coding 明确指定授权仓库，无任务也可执行。相同 SHA 校验内容未变时不重复通知，文档变化时发布 |
| 面板交互 | 切仓与隐藏时不接受过期结果。跨会话更新后重新激活可见。刷新失败有时效提示，选中文档删除后回到索引 |

## 数据核对

在测试实例用以下只读查询核对发布指针及 PR 事实。按平台和仓库筛选本次测试记录，合并与记忆完成时间允许不同。

```sql
SELECT repository_id, base_ref, commit_sha, status, version, refreshed_at
FROM repository_memory_states ORDER BY repository_id;

SELECT platform, repo_owner, repo_name, number, source, state, base_ref, merge_commit_sha, merged_at
FROM pull_requests ORDER BY platform, repo_owner, repo_name, number;
```

记录测试环境、Git 提交、迁移版本、用例编号、结果、失败阶段和复测结论。发布到业务环境与实际数据库升级需单独确认。
