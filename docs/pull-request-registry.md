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

普通轮次从会话历史和当前代码任务获取上下文。创建、关闭、指定查询或续接 PR 时，
平台更新该条 PR 的镜像与对应记忆。只有当前活跃任务绑定了 PR 时，开始新任务前才按编号核对
它是否已经合并或关闭。

## 4. 用户向 PR 追加提交

续接任务时，`openWorkTask` 按已绑定或用户明确指定的 PR 编号查询，随后在派发 Coder 前执行：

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
- 指定 PR 的查询、归属登记与记忆同步：`src/ai_coding_harness/server/pull_tracking.py`
- 工作区同步：`src/ai_coding_harness/server/pr_workspace.py`
- PR 创建登记：`src/ai_coding_harness/tools/git.py`
- 新任务冲突与 PR 续接：`src/ai_coding_harness/tools/work_task.py`
