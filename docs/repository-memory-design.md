# 仓库记忆刷新设计

共享记忆回答“这个仓库的交付目标分支已经具备什么能力”。每个 `repository_id` 维护一套正式记忆，所有会话共享。任务工作区里的未提交改动、临时分支和未合并 PR 只作为当轮分析材料。分支级记忆留待单独设计。

## 三种触发方式

| 触发 | 范围 | 平台行为 |
| --- | --- | --- |
| 首次使用 | 本轮实际需要读取记忆的仓库 | 固定目标提交，全量生成。已经有可信索引时直接读取 |
| 新用户轮次 | 已有发布提交的授权仓库 | 比较远端目标分支与上次发布的提交 SHA。发生变化才增量刷新，历史不连续时重建 |
| 用户明确要求手动刷新 | Coding 主控指定的会话仓库 | `refreshRepositoryMemory(session_repo_id)` 首次初始化，已有版本优先增量。返回执行方式、分支、前后提交、是否更新、文档变化和耗时 |

直接推送和外部 PR 合并都能改变目标分支，下一轮即可发现。普通问答、PR 创建、任务提交、审批恢复和对话收尾都不会单独触发正式发布。手动刷新无需 `openWorkTask`，已有任务和工作树保持原样。多仓目标不清时先澄清。

## 基准与授权

- 从当前用户的 GitHub 或 Gitee PR 目标分支配置解析基准。留空时查询远端默认分支，显式配置无效时停止该仓刷新。既有任务继续使用自己的 `base_ref`。
- `repository_memory_states` 以仓库为主键。`config_user_id` 记录基准配置来源。自动检查遇到基准冲突时停止。原配置用户切换基准后可通过手动全量核验重新建立发布基准。其他用户的冲突配置不能覆盖或注入不同分支的记忆。
- 手动入口只向 Coding 主控开放。执行前、领取更新权和最终确认时核验会话与仓库访问权限。独立模型读取固定提交的资料，无任务工具权限。角色通过 `read_repo_memory` 按需读取索引内的文档。
- 初始化或刷新失败时优先使用同基准的可信旧版，并提示时效。没有可信版本时，直接核验代码。记忆服务失败不阻断正常对话。

## 从远端提交到发布

```mermaid
flowchart TD
    A[QA、Plan、Coding 新用户轮次] --> B[按授权仓库去重]
    B --> P[查询已登记 PR]
    P --> Q[更新 PR 和关联任务]
    B --> C{有发布提交吗}
    C -->|无| W[等待对话首次使用]
    C -->|有| D[查询目标分支最新提交]
    D -->|同基准同提交且就绪| E[跳过生成]
    D -->|基准不一致| F[报告冲突]
    D -->|提交变化或需要恢复| G[核验版本与发布回执]
    G -->|旧提交是祖先且依据完整| H[按差异更新]
    G -->|分支改写或依据不足| I[从固定提交重建]
    G -->|完整发布仅缺业务确认| J[恢复确认]
    H --> K[校验文档与授权并发布]
    I --> K
    K --> L[通知对应仓库]
    J --> L
```

1. `server/turn/chat.py` 并发启动两条流程。`pull_sync.py` 只跟踪已登记且仍需检查的 PR。失败时保留已知事实，不阻止另一条流程。审批恢复和同轮转交不重复触发。
2. `server/repository_memory.py` 按仓库独立执行，最多同时处理三个。无已发布提交的仓库不在轮首生成记忆。远端目标解析失败或锁定的提交与拉取结果不符时不发布。
3. 目标分支和 SHA 相同且发布回执、索引及文档完整时，自动检查与普通手动刷新均跳过生成。只有用户明确要求全量重建时，主控才传 `force_rebuild=true`。此时即使 SHA 相同也重新生成，草稿相同且原发布完整时不重复发布。
4. 正常前进时按前次成功发布到当前提交的差异更新。失败后仍从上次成功提交追赶。历史改写或缺失可信旧文档时全量重建。

5. `memory_snapshot.py` 从固定 Git 对象筛选资料，过滤敏感路径和内容。`memory_increment.py` 与 `memory_draft.py` 校验变更证据、文档结构及删除范围，生成主索引与详情。全量核验使用受限的代码与文档样本，不保证遍历仓库每一行。
6. `memory_publication.py` 批量写入文档、备份及发布回执。主索引位于 `/memories/<platform>/<owner>/<repo>/index.md`。独立的 `history/changes.md` 与 `working/decisions.md` 保留。删除仅限上次发布拥有且内容可核对的文档。

## 一致性与恢复

| 数据 | 含义 |
| --- | --- |
| `repository_memory_states.commit_sha` | 最近确认发布的目标提交。`version` 用于防止过期执行覆盖新版 |
| `pull_requests.merged_at`、`merge_commit_sha` | 平台合并事实，独立于记忆更新 |
| `head_sha`、`synced_head_sha` | PR 源分支与已同步工作区的提交，不能替代目标分支提交 |

仓库状态为 `pending`、`initializing`、`ready`、`refreshing` 或 `failed`。领取时检查版本与进行中的执行，超出模型主超时再加 60 秒的旧执行可回收。确认前复查授权、版本和固定目标。

同库 PostgreSQL Store 复用业务事务。独立 Store 在自己的事务中发布并保存回执。若文档已写入但业务确认中断，下次执行检查回执的仓库、基准、版本、文档摘要和目标提交，一致时仅恢复发布确认。失败不会撤销 PR 合并，也不会将任务改回进行中。

## 模型与面板读取

`RepositoryMemoryService.read_index` 和 `read_document` 使用相同的访问检查。会话内以 `session_repo_id` 定位绑定，`repository_id` 用于共享记忆和变更通知。每次读取最新完整发布内容，详情必须在最新目录内。单次读取遇到发布切换时重读，核验失败时不混用两份正文。不同调用允许读取不同版本。

| 返回状态 | 可用内容 |
| --- | --- |
| `empty`、`initializing` | 提示尚未初始化或正在初始化，无正文 |
| `ready` | 最新发布正文 |
| `refreshing`、`stale` | 仅在同基准旧版可核验时展示正文并提示时效 |
| `conflict`、`unavailable` | 无正文。授权失效时也不返回仓库敏感信息 |

面板显示分支、短 SHA、更新时间及状态。“重新读取”只访问读取接口。发布成功后 `memory_changed` 按仓库实体编号通知。可见页重新查询，隐藏页再次激活时重读，未打开的仓库不发请求。保留目录展开状态和阅读位置，选中文档被删除时回到主索引。

## 日志与排查

在 `ai_coding_harness.server.repository_memory` 中查找 `repository_memory repository_id=`。实际执行记录 INFO，空闲和缓存命中为 DEBUG，失败、超时、取消及基准冲突为 WARNING。

- `trigger` 区分 `initial`、`branch`、`manual`。`mode` 标记全量、增量、重建、已覆盖、回执恢复或无变化等路径。
- `base_commit` 是上次发布提交，`target_commit` 是本次目标或补记的提交。缺失或格式无效时记为 `-`。
- `duration_ms` 包含排队耗时。排查失败时先看 `status` 和 `failure_stage`，例如 `resolve_base`、`ancestry`、`revise`、`generate`、`publish`。刷新日志不记录地址、分支名、标题、凭据、原始异常、代码或模型正文。

参见[记忆模板](repo-memory-template.md)、[验收清单](repository-memory-acceptance.md)与[工作区设计](task-workspace-design.md)。
