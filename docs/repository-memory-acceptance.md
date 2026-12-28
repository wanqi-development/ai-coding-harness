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
python -m pytest -q -rs tests/test_memory_tool.py tests/test_tool_registry.py tests/test_profiles.py tests/test_prompts.py tests/test_work_task_binding.py tests/test_target_scope.py tests/test_work_task_lifecycle.py
python -m pytest -q -rs tests/test_pull_requests.py tests/test_pr_workspace.py tests/test_interrupts.py tests/test_git_approvals.py tests/test_memory_route.py tests/test_resources.py
python scripts/check_prompts.py
npm --prefix frontend test
```

`tests/test_memory_refresh.py` 使用本地真实 Git 对象和数据库，模拟 GitHub、Gitee HTTP 响应及模型输出。远端认证、平台实际分页和线上模型质量需要在获准的集成环境另验。

## 升级与回滚

1. 在空白隔离实例执行 `alembic upgrade head`，用 `alembic current` 确认包含 `da7b4e028c36`。本阶段该版本为 head。检查 `repository_memory_states` 和 PR 新字段可用。
2. 存量测试从 `c8e4a1f97b62` 开始，准备已合并的平台 PR、已合并外部 PR、open 和 closed PR，以及关联任务、仓库和提交回执。升级后两个已合并 PR 为 `pending`，其余处理状态为空。旧 `synced_head_sha` 和任务关系原样保留。迁移不调用远端，也不假定已有记忆已发布。
3. 验证空白分支、负版本、无效仓库、错误 SHA、缺少提交的 ready 状态、未合并 PR 的处理状态及与完成时间矛盾的回执均被拒绝。
4. 在该隔离实例执行 `alembic downgrade c8e4a1f97b62`，对比原表与升级前快照。**降级会删除记忆状态表及四个新增 PR 字段，失去扫描水位、合并证据和处理进度。** 再次升级后重新登记已合并 PR 为待处理，不能据此恢复原发布进度。降级不负责回退独立 Store 内容。

## 功能验收

| 编号 | 操作 | 通过条件 |
| --- | --- | --- |
| 01 | 绑定 A、B，仅询问 A 的代码，再重复询问 | 仅 A 初始化一次，详情可读，B 不批量生成，无新增任务 |
| 02 | 配置留空、指定不存在的分支、切换有效基准，再以另一用户使用冲突配置 | 留空探测远端默认分支。错误配置不污染旧版。原配置用户可重建，其他用户冲突时不会覆盖或注入错分支内容 |
| 03 | 在任务分支留下未提交修改，直接推送目标分支，再发送普通消息 | 未合并内容不写入共享记忆，直接推送单独发生时生成次数为零，任务和工作区不变 |
| 04 | 分别在 GitHub、Gitee 模拟外部 PR 合并至目标分支，发送新消息，重复一次 | 每个平台只登记一条 `external`，无新 WorkTask。首次发布后为 `completed` 且有时间，复扫不重复生成 |
| 05 | 已登记平台 PR 先关闭、重开再合并，另一个 PR 合并到非基准分支 | 平台归属保留。业务状态按实际变化，非基准分支不触发共享发布。多仓任务按原生命周期收口 |
| 06 | 模拟多页、乱序编号、部分页面失败及单仓超时 | 失败仓库不推进水位，其他仓库继续。已登记的待处理合并可补偿，重扫不重复写入 |
| 07 | 用普通合并、压缩合并及变基合并更新目标分支 | 对比已发布提交与目标提交。已覆盖只确认回执，历史改写或缺失合并 SHA 可重建，远端尚未包含已知合并时等待重试 |
| 08 | 同仓并发、注入模型超时或非法证据，随后恢复 | 仅有效执行能发布。失败保留旧版和未完成项，合并业务状态保持，下一轮可恢复，迟到结果不能覆盖新版 |
| 09 | 模拟同库发布失败、独立 Store 发布后业务事务中断 | 同库全部回滚。独立 Store 核验已发布内容后补记匹配的 PR，模型不重复生成 |
| 10 | 分别在无任务、有任务、多仓目标不明和授权撤销时要求“刷新仓库记忆” | 仅 Coding 主控可调用。明确目标直接全量核验，歧义先澄清，撤权拒绝。返回分支、提交和文档变化，无变化如实报告，原任务不变 |
| 11 | 在 QA、Plan、Coding 新轮次、审批恢复和技能管理中检查调用 | 前三类按新轮次同步一次，恢复与技能管理跳过。普通收尾不发布，角色工具与审批边界不变 |
| 12 | 打开记忆树、索引、详情与资源预览，再删除一个已有功能并刷新 | 索引与详情同步，删除项不再可读，索引外路径返回 404。历史、人工决策与其他仓库内容保留，预览受会话权限约束 |
| 13 | 查找 `repository_memory repository_id=` 对应的初始化、手动、增量与失败日志 | 基准/目标 SHA、触发、耗时、失败阶段可查。失败不计为已处理，编号展示各限 20 个，日志不包含原始异常、标题、源码或凭据 |

## 数据核对

在测试实例用以下只读查询核对发布指针及回执。按平台和仓库筛选本次测试记录，合并与记忆完成时间允许不同。

```sql
SELECT repository_id, base_ref, commit_sha, status, version, refreshed_at, pr_scanned_until
FROM repository_memory_states ORDER BY repository_id;

SELECT platform, repo_owner, repo_name, number, source, state, base_ref, merge_commit_sha,
       memory_status, memory_synced_at
FROM pull_requests ORDER BY platform, repo_owner, repo_name, number;
```

记录测试环境、Git 提交、迁移版本、用例编号、结果、失败阶段和复测结论。发布到业务环境与实际数据库升级需单独确认。
