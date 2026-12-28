# 仓库记忆刷新设计

共享记忆回答“这个仓库的交付目标分支已经具备什么能力”。每个 `repository_id` 维护一套正式记忆，所有会话共享。任务工作区里的未提交改动、临时分支和未合并 PR 只作为当轮分析材料。分支级记忆留待单独设计。

## 三种触发方式

| 触发 | 范围 | 平台行为 |
| --- | --- | --- |
| 首次使用 | 本轮实际需要读取记忆的仓库 | 固定目标提交，全量生成。已经有可信索引时直接读取 |
| 发现目标分支合并 | 有已发布基准且存在待处理 PR 的仓库 | 按仓库合并处理，优先增量更新。尚未初始化时等待首次使用 |
| 用户明确要求手动刷新 | Coding 主控指定的会话仓库 | `refreshRepositoryMemory(session_repo_id)` 全量核验，返回分支、提交、是否更新和文档变化 |

直接推送可以在下次手动核验或后续合并刷新时纳入。普通问答、PR 创建、任务提交、审批恢复和对话收尾都不会单独触发正式发布。手动刷新无需 `openWorkTask`，已有任务和工作树保持原样。多仓目标不清时先澄清。

## 基准与授权

- 从当前用户的 GitHub 或 Gitee PR 目标分支配置解析基准。留空时查询远端默认分支，显式配置无效时停止该仓刷新。既有任务继续使用自己的 `base_ref`。
- `repository_memory_states` 以仓库为主键。`config_user_id` 记录基准配置来源。原配置用户切换有效基准后，清空旧发布指针和扫描水位，按需全量初始化。其他用户的冲突配置不能覆盖或注入不同分支的记忆。
- 手动入口只向 Coding 主控开放。执行前、领取更新权和最终确认时核验会话与仓库访问权限。独立模型读取固定提交的资料，无任务工具权限。角色通过 `read_repo_memory` 按需读取索引内的文档。
- 初始化或刷新失败时优先使用同基准的可信旧版，并提示时效。没有可信版本时，直接核验代码。记忆服务失败不阻断正常对话。

## 从 PR 发现到发布

1. QA、Plan、Coding 新用户轮次在主对话执行前调用 `server/turn/pull_sync.py`。按逻辑轮次和仓库去重，审批恢复跳过。扫描并发上限为 3，单仓超时 10 秒，整轮扫描上限 15 秒。
2. 同步已登记的 PR，包括重开和非目标分支的状态变化。对未登记且确认合并到基准分支的 PR，按平台、仓库、编号登记为 `external`，不创建任务，不覆盖已有平台归属。其他入口确认合并时也记录待处理事实。PR 业务状态和 WorkTask 生命周期独立于记忆生成结果。
3. GitHub 按更新时间倒序分页，并保留 5 分钟重叠区间。缺失时间或顺序异常时继续全量核对。Gitee 遍历全部分页。完整扫描成功才推进 `pr_scanned_until`。即使本次扫描失败，已有待处理项仍可重试。
4. `server/repository_memory.py` 按仓库领取更新权，锁定目标提交。以 Git 祖先关系判断合并是否已覆盖。已覆盖时只补回执，正常情况比较上次发布提交和当前目标提交。合并 SHA 缺失、历史改写或增量依据不足时从目标快照重建。若已知远端跟踪分支落后于合并结果，则保留旧版等待重试。
5. `memory_snapshot.py` 从固定 Git 对象筛选资料，过滤敏感路径和内容。`memory_increment.py` 与 `memory_draft.py` 校验变更证据、文档结构及删除范围，生成主索引与详情。全量核验使用受限的代码与文档样本，不保证遍历仓库每一行。
6. `memory_publication.py` 批量写入文档、备份及发布回执。主索引位于 `/memories/<platform>/<owner>/<repo>/index.md`。独立的 `history/changes.md` 与 `working/decisions.md` 保留。删除仅限上次发布拥有且内容可核对的文档。

## 一致性与恢复

| 数据 | 含义 |
| --- | --- |
| `repository_memory_states.commit_sha` | 最近确认发布的目标提交。`version` 用于防止过期执行覆盖新版 |
| `pr_scanned_until` | 完整扫描的水位，不能证明对应文档已发布 |
| `pull_requests.merged_at`、`merge_commit_sha` | 远端合并证据，区别于源分支 `head_sha` 和工作区 `synced_head_sha` |
| `memory_status`、`memory_synced_at` | PR 的记忆处理进度，完成时才有确认时间 |

仓库状态为 `pending`、`initializing`、`ready`、`refreshing` 或 `failed`。领取时检查版本与进行中的执行，超出模型主超时再加 60 秒的旧执行可回收。确认前复查授权、版本及合并证据。

同库 PostgreSQL Store 复用业务事务。独立 Store 在自己的事务中发布并保存回执。若文档已写入但业务确认中断，下次执行检查回执的仓库、基准、版本、文档摘要与合并证据，只补记匹配的 PR。失败不会撤销 PR 合并，也不会将任务改回进行中。

## 日志与排查

在 `ai_coding_harness.server.repository_memory` 中查找 `repository_memory repository_id=`。实际执行记录 INFO，空闲和缓存命中为 DEBUG，失败、超时、取消及基准冲突为 WARNING。

- `trigger` 区分 `initial`、`merge`、`manual`。`mode` 标记全量、增量、重建、已覆盖、回执恢复或无变化等路径。
- `base_commit` 是上次发布提交，`target_commit` 是本次目标或补记的提交。缺失或格式无效时记为 `-`。
- `pending_count` 和 `processed_count` 区分待处理与已确认数量。`pending_prs`、`processed_prs` 各展示前 20 个编号。仅业务事务完成后计入已确认。
- `duration_ms` 包含排队耗时。排查失败时先看 `status` 和 `failure_stage`，例如 `resolve_base`、`coverage`、`revise`、`generate`、`publish`。刷新日志不记录地址、分支名、标题、凭据、原始异常、代码或模型正文。

参见[记忆模板](repo-memory-template.md)、[验收清单](repository-memory-acceptance.md)与[工作区设计](task-workspace-design.md)。
