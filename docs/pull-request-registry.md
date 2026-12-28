# PR 归属、方案关联与代码同步

## 1. 为什么需要 PR 表

PR 创建者显示的是 token 所属账号；人工和 Agent 共用同一个 token 时，二者无法靠 `user`
字段区分。标题前缀容易被编辑，也不能作为稳定事实。

`pull_requests` 表以平台上稳定的 PR 坐标
`(platform, repo_owner, repo_name, number)` 为唯一键，保存：

- 状态、标题、链接、创建者；
- `head_ref` / `base_ref`；
- 远端最新 `head_sha`；
- 最后一次安全同步进沙箱的 `synced_head_sha`；
- `session_id` 与产出它的 `plan_id`；
- `source`：`agent / legacy_agent / external / unknown`。

一个 plan 可以关联多个替代 PR，因此 `plan_id` 不设唯一约束。

## 2. 归属规则

- `create_pr` 新建或复用 PR 成功后立即登记为 `agent`，同时写本轮 `plan_id` 和 head SHA。
- 已有的归属记录持续保留。首次按编号读取的历史 PR 仍可登记为 `unknown`。

## 3. 按需 PR 查询

QA、Plan、Coding 每个新用户轮次按授权仓库核对数据库已登记的 PR，开放记录优先，关闭未合并的记录按复查策略检查是否重开。未登记的外部 PR 不在轮首扫描范围内。审批恢复和同轮转交不重复同步。

已成功仓库不因任务打开或 Coder 派发而重新遍历。依赖整体状态的操作只对影响结果的失败仓库补偿核验。查询指定 PR、按 PR 打开、创建查重和远端写入另行核对实际目标。状态写入时汇总关联仓库，仅全部 PR 合并才将活动任务记为 `merged`。

同仓库下的 PR 编号与仓库实体编号共同标识审查目标。`pull_request_id` 是登记表主键，`review_id` 是审查报告编号。回评须核对本轮报告和目标归属。仓库记忆的更新依据见[发布设计](repository-memory-design.md)。

### 纯平台操作与工作区边界

以下四个工具通过当前用户的会话仓库绑定访问 Gitee 或 GitHub。每次调用先核对用户、会话、仓库身份及访问权限，再创建目标平台客户端。权限无法核实时停止。它们不打开任务，不选择本地目录，也不克隆、抓取、切换、清理或重建工作区。启动会话或轮次时的沙箱初始化仍沿用原流程。

| 工具 | 定位与核验 |
| --- | --- |
| `get_pr_info` | 按已绑定的仓库地址列出 PR，或按链接读取单个 PR。读取详情时可以登记或刷新平台记录 |
| `list_pr_comments` | 在指定仓库读取给定 PR 编号的评论 |
| `comment_pr` | 核对本轮已保存的审查报告、仓库、PR 编号和数据库归属。存在多份报告时须传入匹配的 `review_id` |
| `close_pr` | 取得用户明确授权后先核对平台状态。仅对开放的 PR 按需发布关闭原因，再关闭并回查。关闭响应丢失时只核验结果，不自动重发 |

多仓时，完整链接或 `owner/repo` 能唯一匹配会话仓库即可查询。若两个平台存在同名仓库，使用带平台域名的完整链接或指定 `session_repo_id`。只提供 PR 编号时，多仓会话必须指定 `session_repo_id`。地址与编号冲突时拒绝调用，不能借用其他仓库的凭据。并发关闭同一仓库的同一 PR 时，同轮内串行核验和执行，其他仓库独立处理。

`prepare_pr_review` 仍按需准备审查代码。`create_pr` 仍要求已有任务工作区，并执行提交、推送和交付校验。对应测试见[平台工具验收](../tests/test_platform_pr.py)与[审查报告核验](../tests/test_reviews.py)。

## 4. 用户向 PR 追加提交

只读查询不创建任务。实际处理 PR 时复用原任务或按外部 PR 创建新任务。首次访问对应工作区时执行安全同步。

1. 检查工作区是否干净；
2. `git fetch origin <head_ref>`；
3. 校验 fetch 到的提交就是 PR 当前 `head_sha`；
4. 本地分支不存在则创建；存在时只允许它是远端祖先；
5. 切到 PR 的 `head_sha`；
6. 成功后更新 `synced_head_sha`。

工作区无法安全同步时，工具回报原因，本轮不会派发代码修改。当前分支已在目标 SHA 的
未提交工作可以继续保留。

## 5. 相关代码

- ORM：`src/ai_coding_harness/db/models.py`
- DAO：`src/ai_coding_harness/db/dao/pull_requests.py`
- 指定 PR 的查询、归属登记与状态同步：`src/ai_coding_harness/server/pull_tracking.py`
- 工作区同步：`src/ai_coding_harness/server/pr_workspace.py`
- PR 创建登记：`src/ai_coding_harness/tools/git.py`
- 新任务冲突与 PR 续接：`src/ai_coding_harness/tools/work_task.py`
