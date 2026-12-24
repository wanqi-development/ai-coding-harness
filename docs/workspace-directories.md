# 沙箱工作区目录与读写权限

沙箱根目录为 `/ai_coding`。下表汇总各目录的用途与读写权限。

**这张表是执行口径，不只是约定**：每个智能体的可写范围写在
`src/ai_coding_harness/safety/policy.py` 的策略表里，由 `BoundaryMiddleware` 两层落实 ——
越界的写工具直接从模型的工具清单里撤掉（看不见），命令与参数的越界在调用前拦下并返回一条
可读的拒绝理由。`safety/permissions.py` 另有一层与角色无关的底线（凭据、提权、毁机器、
破坏性 git）。

## 目录权限总览

| 目录 | 用途 | 权限 | 说明 |
|------|------|------|------|
| `/ai_coding/project/` | 项目代码（仓库 clone） | **条件读写** | 只有主控编码形态与 coder 可读写，其余只读 |
| `/ai_coding/policies/` | 代码规则 | 只读 | 平台预置，任何智能体都不许改 |
| `/ai_coding/skills/` | 技能 | 只读 | 平台预置，任何智能体都不许改 |
| `/ai_coding/output/` | 输出资料 | **谁也不写** | 没有回传通路（API / 前端一处都不读它），写进去用户取不到 —— 结论一律进回复 |
| `/ai_coding/review/` | 审查报告 | 条件可写 | code-review 写审查报告 |
| `/ai_coding/tmp/` | 临时/中间过程 | 条件可写 | 分析中间文件 |
| `/ai_coding/.secrets/` | 凭据 | **不可读不可写** | root 所有，会话 git 令牌保密 |
| `/ai_coding/.m2/` | Maven 本地仓库缓存 | 不设限 | 挂在卷上跨容器重建存活，模型不用管 |
| `/tmp`、`/dev/*` | 沙箱自带临时区与设备文件 | 不设限 | 随沙箱销毁、没有读方，逐角色计较无意义 |

Standalone 下 `/ai_coding/project` 只是逻辑路径。它的物理目录是宿主机
`%HARNESS_HOST_HOME%\projects\<session-id>`（例如
`D:\ai-coding-harness-runtime\projects\<session-id>`），由 Windows 启动器注入并挂进
bubblewrap。因此项目代码在会话销毁后仍保留；同一会话重建时继续挂回同一目录。

## 按智能体的读写矩阵

主控按**形态**（`agent/profiles.py`）、子智能体按**角色**各取一行。

| 智能体 | project | tmp | output | review |
|--------|---------|-----|--------|--------|
| 主控 `orchestrate`（编码） | **读写** | 可写 | — | 可写 |
| 主控 `plan`（出方案） | — | — | — | — |
| 主控 `qa`（问答 / 解释 / 排查） | — | 可写（取证台账） | — | — |
| 子智能体 `planner` | — | — | — | — （写工具已撤掉） |
| 子智能体 `coder` | **读写** | 可写 | — | — |
| 子智能体 `reviewer` | — | 可写 | — | 可写 |

空白格 = 该智能体不写这个目录：写文件类工具会被撤掉，`execute` 里的写动词 / 重定向
在调用前被拦下。**没登记名字的智能体按最保守处理**（一律不写），而不是放开。

> **这张表只管沙箱目录。** 仓库记忆在 StoreBackend 上，不在沙箱里、也不受上表约束：
> 主索引是 `/memories/<platform>/<owner>/<repo>/index.md`，功能、接口、架构和历史详情在同名目录
> 目录下。模型正文由 `orchestrate`（coding）写；
> PR 新增记录与状态由轮首 / 轮末平台同步写。`qa` 与 `plan` 没有写正文的工具。
> 工具子集见 `tools/register.py` 的 `_FORM_TOOLS`。

> 已有 PR 的审查、回评和继续修改也归 `coding`，因此工具与目录边界不变；差异只来自
> 当前 work task 与 PR 状态，不靠逐轮意图文案或状态闸门。

> 沙箱之外还有两个前缀，**不在沙箱里、也不受上表约束**：`/conversation_history/`
> （会话压缩流水，deepagents 摘要中间件写）与 `/large_tool_results/`（过大的工具结果）。
> 它们被 `backends/composite.py` 路由到 `StoreBackend`（与仓库记忆同一个持久库、不同
> namespace），所以沙箱销毁或重建后仍在 —— 别把它们当沙箱路径去 `/ai_coding/` 下找。

## 关键规则

1. **`/ai_coding/.secrets/`**：存放平台注入的会话 git 令牌（Gitee / GitHub，0400）。智能体**绝不能读取、复制或引用**其内容；命令层按路径关键字直接拒绝，`read_file` / `ls` 这类文件接口也单独拦一道。凭据只由 askpass / create_pr / comment_pr 在受控路径内消费。
2. **`/ai_coding/policies/`、`/ai_coding/skills/`**：平台预置的规则与技能，谁都不许改（`execute` 写到这两个目录同样被拒）。
3. **`/ai_coding/project/`** 下的 QA 从当前会话项目根目录开始，可只读检查所有已有仓库、方案和 PR 工作区。
   QA 不调用 `openWorkTask`，不克隆、同步或切换分支。用 `listPlanRepositories` 返回的
   `repository_id` 定位目录，并核对分支及未提交修改。明确的修改请求交给 Coding 绑定工作区。
4. **出方案不落文件**：方案通过草稿和步骤工具落库，再由 `publishPlan` 发布，不另存一份文件 —— 主控 `plan` 与子智能体
   `planner` 同形，写工具都已撤掉。仓库记忆另走 `save_repo_memory` /
   文档级 `save_repo_memory`（StoreBackend），与沙箱文件不是一回事。
5. **`/ai_coding/output/` 谁也不写**：它**没有回传通路** —— API / 前端一处都不读它，卷也只挂 `project`，写进去的文件随沙箱销毁、用户取不到，落成文件等于把答案藏起来。结论、报告一律进回复；`/ai_coding/tmp/` 是中间过程文件（按角色给，见上表），`/ai_coding/review/` 是审查报告。
## 已知缺口

判定是「反滑不反敌」：拦的是模型手滑与越界意图，不是铁了心绕的对手。

- QA 的相对写入路径从会话项目根目录解析，识别直接写命令、重定向和部分脚本写入。命令检查不能替代操作系统只读挂载，间接执行或动态构造的路径仍可能无法识别。
- 间接执行看不出：`find … | xargs rm`、`python -c "open(...,'w')"`、`base64 -d | sh` 这类绕法不管。真正不可挽回的那批由 `permissions.py` 的底线兜。
- 同一件事的另一层：`OpenSandboxBackend.aexecute` 仍跑一遍 `CommandSafety`，是底线规则的第二道（这里的中间件拒绝能给出可读理由，那边只能把理由塞进命令输出）。**按角色的目录范围只有中间件这一道** —— 后端是会话级共享的（一个会话一个后端，换形态不重建），挂不上按角色的范围。

## 与 skill 的对应

- `ai-coding-implementation`（coding）：写 `/ai_coding/project`，其余只读 —— 由主控编码形态与 `coder` 执行。
- `repo-bootstrap-analysis`：project 只读，中间文件写 `/ai_coding/tmp`，**报告进回复、不落文件** —— 执行者（编码形态 / qa / `planner`）口径一致；`planner` 只跑其中的只读部分，产物并入方案。结论最终由 coding 收尾写回仓库记忆。
- `code-review`：project 只读，写 `/ai_coding/review` + `/ai_coding/tmp` —— 由 `reviewer` 执行。


## Coding 主控的任务绑定

Coding 主控在每次模型调用前收到本轮工作区绑定状态、操作类型、目标约束及本会话最多 10 条活跃任务候选。候选查询按用户、会话和仓库绑定限定，只读查询保留现有任务状态。候选仅用于核对目标，绑定和授权仍由原任务流程校验。

未绑定时，PR 查询、创建、评论、关闭及任务管理工具保持可见。调用返回 `WORKSPACE_REQUIRED` 和 `next_tool=openWorkTask`，模型核对目标后单独绑定，成功后重试原操作。PR 引导工具与绑定后的真实工具复用参数模型。创建 PR、登记提交和更新任务还要求绑定具体代码任务。

仓库文件和命令工具随工作区绑定开放。QA、Plan、审查主控和子智能体沿用各自的工具边界。绑定失败后的原目标约束、关闭工具的独立调用要求及现有 Git 审批继续生效。纯问答和诊断结果解释允许直接回答。

入口为 `agent/middleware/work_task_binding.py`、`tools/register.py`、`tools/git.py` 和 `agent/middleware/boundary.py`。
