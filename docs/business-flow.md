# 业务流程图：从新建会话到一轮结束

这张图回答一个问题：**用户按下「发送」之后，系统里到底发生了什么、在哪些地方分叉**。
图的依据是代码本身（每一步末尾都标了落在哪个文件），不是设计意图 —— 改流程时请连同本文一起改。

> 渲染：下面用的是 Mermaid。在 Gitee 仓库页、VS Code（装 Mermaid 插件）或支持 Mermaid 的
> Markdown 阅读器里能直接看图；纯文本环境读源码也是完整的。

---

## 一、总览

```mermaid
flowchart TD
    A1["① 前端：填仓库地址 + 授权（POST /sessions）"] --> A2{"该仓库已有活跃会话？"}
    A2 -->|"有：复用"| A3["不新开沙箱，直接用它"]
    A2 -->|"没有：新建"| A4["库里记 sessions + repo<br/>(token 落库，版本库里只有代码)"]
    A4 --> A5["后台建工作区（沙箱容器 ~10s）<br/>前端按 workspace_status 显示进度"]

    A3 --> B0
    A5 --> B0

    B0["② 前端 POST /chat/{session_id}（SSE 流式返回）"] --> B1{"会话正在排队、执行或等待中断决定？"}
    B1 -->|"是"| B2["409：等当前轮次结束或接回执行"]
    B1 -->|"否"| B3["消息与自填回答脱敏，创建 PostgreSQL 执行记录 queuing"]
    B3 --> BD["Gateway 构造 ChatJob 或 ResumeJob，经 publish_job 投递"]
    BD --> B4{"Redis 确认入队？"}
    B4 -->|"未确认"| B5["Gateway 按退避时间用原执行 ID 重试"]
    B5 --> BD
    B4 -->|"已确认"| B6["queued：Worker 领取任务"]
    B6 --> BL{"AgentWorker 取得 Redis 会话执行租约？"}
    BL -->|"未取得"| BR["保留队列消息，等待重领"]
    BL -->|"取得"| B7["启动 Watchdog，校验执行记录并原子认领为 running"]
    B7 -->|"普通聊天"| B8["Worker 识别意图，准备聊天记录与任务上下文"]
    B8 --> C0

    C0["③ ensure_runtime：重连或新建沙箱 + 按需续期"] --> C1{"工作区可用？"}
    C1 -->|"不可用"| C2["error 帧：代码工作区不可用<br/>(前端可点重试)"]
    C1 -->|"可用"| C3["本轮意图已判定<br/>(PR 状态不改写意图)"]
    C2 --> Z2["结束：done"]
    C3 --> E0["⑤ profile_for(intent) → 形态<br/>加载仓库记忆并注入"]
    E0 --> E4
    E4["边界中间件按形态裁工具<br/>越界调用直接拒"]
    E4 --> E5["astream_events：模型 ↔ 工具 循环<br/>(循环守卫 / 错误兜底 / 脱敏)"]
    E5 -->|"发生业务中断"| P0["保存中断与 checkpoint，本次执行以 paused 收尾"]
    P0 --> P1["用户提交决定或 Gateway 处理到期"]
    P1 --> P2["沿用 run_id，创建新的恢复 execution_id"]
    P2 -->|"同事务写入决定和 queuing 记录"| BD
    B7 -->|"恢复任务：从原 checkpoint 继续"| E5
    E5 -->|"继续执行"| F1{"本轮形态挂子智能体？<br/>(coding)"}
    F1 -->|"挂：派子智能体"| F2["planner → coder → reviewer（见 §四）"]
    F1 -->|"不挂"| F3["主控自己干：<br/>qa 问答 / 解释 / 排查，或 plan 出方案"]

    F2 --> G0
    F3 --> G0
    G0["⑥ 把正文与待办落库（assistant 记录）"] --> G1{"本轮形态要沉淀记忆？<br/>(coding)"}
    G1 -->|"要"| G2["轮末打底：按 Gitee 实况刷新记忆<br/>(文件头 / PR 状态 / 摘老表)"]
    G1 -->|"不要"| G3["不动记忆"]
    G2 --> Z5["Worker 写数据库终态，发送 done，释放租约并确认队列任务"]
    G3 --> Z5

    Z5 -.-> H1{"⑦ 用户接下来做什么"}
    H1 -->|"继续问"| B0
    H1 -->|"点「终止」"| H2["POST /sessions/{id}/cancel<br/>取消 task + 中断标记（不产 error 帧）"]
    H1 -->|"刷新 / 断线重连"| H3["GET /chat/{id}/stream?execution_id=E&after=N<br/>从同一次执行的事件游标继续"]
    H1 -->|"删会话"| H4["DELETE /sessions/{id}<br/>取消运行 + 销毁沙箱 + 库里标 destroyed"]
    H1 -->|"在 Gitee 上合并 PR"| H5["下一轮刷新时状态改成「已合并」<br/>(合并永远由人工做)"]
```

SSE 订阅可在任务排队时建立，第一条输出事件创建 Redis Stream。浏览器断线后，Worker 继续执行。Redis 事件过期或已被裁剪时，前端重新读取数据库中的聊天记录。同一逻辑轮次内的恢复执行继续更新原助手记录。

Gateway 在事务提交后通过 `job_delivery.deliver()` 将普通聊天和中断恢复分别构造成 `ChatJob`、`ResumeJob`，统一由 `GatewayRunHub.publish_job()` 发布。同一任务的直接投递通过行锁串行处理。后台补投用 `SKIP LOCKED` 跳过正在投递的记录，并按原执行 ID 重试到期任务。

普通聊天在会话锁外解析会话、脱敏并检查 Redis。在 PostgreSQL 会话变更事务内重新确认会话仍活跃，检查活跃执行和待处理中断，然后写入 `queuing`。Worker 开始执行后由 Redis 租约保证同一会话的互斥，执行进度与终态保存在 PostgreSQL。

Watchdog 负责续期。丢失执行租约时，Worker 中止正在执行的任务并保留消息待重领。Gateway 扫描到遗留的 `running` 记录时，尝试获取同一把租约，获取成功后按当前状态将遗留执行收尾为 `interrupted`，避免重复执行工具。用户主动取消时，任一 Gateway 都可写入该执行 ID 对应的取消信号，Worker 提交 `cancelled`，再发送带取消标记的 `done`。

### 一轮执行与结果收尾

普通聊天和中断恢复准备好各自的图输入后，都调用 `server/turn/runner.py` 中的 `TurnExecutor.execute()`。

| 组件 | 执行职责 |
| --- | --- |
| `TurnExecutionScope` | 打开和结束本次审计，在退出时报告执行结果并按需清理 PR 审查快照。Worker 根据结果写入物理执行终态。 |
| `TurnGraphRunner` | 消费 LangGraph 流，并发送工具、计划、审查和实时用量事件。工作区绑定完成后自动续跑。需要用户决定时先绑定中断及恢复上下文，再发送审批事件。 |
| `TurnOutputCheckpoint` | 按逻辑轮次 ID 定时保存输出，只在内容有变化时写入。审批暂停时先等待定时任务退出，再强制保存暂停快照，随后发送暂停的 `done`。 |
| `TurnFinalizer` | 完成时保存助手记录、澄清、用量和变更信息，再依序发送正文或澄清、变更及最终用量事件。取消、异常和执行限制触发的中断按各自路径保存已生成的内容。 |

恢复执行时，图从原检查点继续，结果沿用同一逻辑轮次的助手记录。业务中断的审批事件由 Gateway 转成 SSE `interrupt` 帧。

---

## 二、分叉：意图怎么定

先识别真实意图；PR 状态只作为上下文，写操作冲突由 work task 判断（`server/intent.py`）：

| 关 | 判据 | 说明 |
| --- | --- | --- |
| 1. 强口令 | 强关键字命中，**不调任何模型** | 「出方案」「实施」「按评审意见修改」等 |
| 2. 分类模型 | 根据上一轮意图、对话和本轮输入判定 | 上下文默认包含最近六个完整轮次、窗口内的中断消息和本轮消息，可通过 `INTENT_HISTORY_TURNS` 调整 |
| 失败 | 未配置 / 超时 / 报错 / 非法标签 / 低置信度 | 直接进入 `qa` 意图澄清，不使用弱关键字兜底，没有默认意图 |

意图分类使用消息和会话历史。PR 事实在操作指定 PR 时按需获取。

### 多步澄清

1. 澄清弹窗逐步收集回答。点击预设选项会自动前进，点击「其他」会展开输入框。去除首尾空白后的自填内容须为 1 至 2000 个字符。返回上一步可继续编辑，确认页展示当前选定的全部回答。
2. 前端随 `clarification_id` 一次提交全部 `answers`。每项包含 `step_id` 以及预设下标 `choice` 或自填文本 `other`。
3. Gateway 在写入 `queuing` 记录前静默脱敏 `message` 和 `answers[].other`。正常受理响应不携带匹配提示，聊天输入区和自填区域始终显示固定凭据提示。任务重试只使用脱敏后的载荷。
4. Worker 核对步骤、消费待澄清记录，并按步骤顺序把回答合并进原始消息。首步选预设时沿用绑定意图，首步自填时用合并后的消息重新识别意图。普通聊天和业务中断恢复仍沿用各自的入口。

`qa` 对仓库工作区只读、不改变 PR，但可把经过代码验证的分析结论、缺口和风险写入仓库记忆，
其中缺口与风险必须带代码路径或验证提交。

形状与工具子集（`agent/profiles.py` + `tools/register.py`）：

| 意图 | 形态 | 子智能体 | 主控特有的工具 |
| --- | --- | --- | --- |
| `qa` | `qa` | —— | 无需绑定任务，使用 `listPlanRepositories` 及只读工具查看当前会话所有已有工作区。可用时查询 PR、读写分析记忆，可写 tmp 取证台账 |
| `plan` | `plan` | —— | PR 只读、`read_repo_memory`、方案 CRUD；不写仓库记忆 |
| `coding` | `orchestrate` | planner / coder / reviewer | PR 工具、work task 工具、仓库记忆索引/详情写入；`create_pr` 只在主控 |

---

## 三、PR 同步与任务冲突

轮前读取当前代码任务和会话历史。写代码前，主控调用 `openWorkTask` 给出
`same / new / unclear`。没有活跃任务就可以登记新需求。已有活跃任务绑定 PR 时，
`new` 按该 PR 编号核对远端状态，远端合并或关闭后可登记新任务。

`same` 续接当前任务绑定的 PR，或使用用户指定的 `pr_number`。工具查询这一个 PR 后，
在派发 Coder 之前按已核对的 `head_sha` 安全同步工作区。创建、关闭和定点读取 PR 时
同步对应的本地记录与仓库记忆。`MemoryMiddleware` 加载已有记忆。

### Git 中断审批

模型的 `execute` 命令在 BoundaryMiddleware 中先经过 Git 规范化策略：

- `allow`：状态、diff、add/commit、普通 push 等正常开发命令直接执行；
- `approval`：reset/clean/restore、历史改写、force-with-lease、非保护分支远端删除等，
  先保存 `.git/harness-recovery/` 快照，再通过 SSE `interrupt` 帧暂停当前逻辑轮次；
- `deny`：filter-repo/filter-branch、reflog expire、gc --prune=now、mirror push、
  受保护分支强推/删除等直接返回 ToolMessage，不进入审批。

Git 审批仅提供允许和拒绝，不提供关闭方案或终止本轮选项。关闭方案由 deletePlan 独立发起确认，使用普通中断恢复流程，不与 Git 审批联动。

前端通过统一中断接口提交决定。决定与新的 `execution_runs` 记录一并提交到 PostgreSQL，恢复继续使用原 `run_id`，并分配新的 `execution_id`。
Gateway 将 `ResumeJob` 发往与普通聊天共用的 Redis 队列。Worker 据数据库认领，再从 LangGraph 检查点继续原工具调用。刷新页面时，前端查询待处理中断并按恢复执行的 `execution_id` 订阅。审批超时由 Gateway 提交到期决定，投递失败沿用同一个执行 ID 自动重试。
完整接口和恢复机制见 [Gateway / Worker 分离](asgi-worker-split.md#统一中断和恢复)。

---

## 四、coding 的编排环路

```mermaid
flowchart LR
    U["用户：要方案 / 问怎么做"] --> P["planner：读现状 + 出方案<br/>publishPlan 发布方案"]
    P --> W{"用户确认实施？"}
    W -->|"先看看 / 还没定"| X["停下等用户<br/>(不派 coder)"]
    W -->|"确认实施"| C
    V["用户：直接做<br/>(实施 / 直接做 / 确认实施)"] --> Q{"主控先查<br/>get_unexecuted_plan"}
    Q -->|"有未执行的方案"| C
    Q -->|"没有"| P
    C["coder：按方案改 → 自测<br/>commit → push → 回报 submission"]
    C --> M["主控：recordTaskSubmission<br/>合并累计摘要"]
    M --> R["reviewer：读 diff → 分级 findings<br/>save_review(stage=local)"]
    R --> S["主控：展示改动、验证与 findings"]
    S --> T{"用户决定"}
    T -->|"继续改"| K["coder 修改 → reviewer 重新 save_review<br/>旧代码版本的审查自动失效"]
    K --> S
    T -->|"明确创建 PR"| D["主控：从 work task 读取 branch/base<br/>create_pr"]
    D --> P["reviewer：审最终 PR Diff<br/>save_review(stage=pr) → comment_pr"]
    P --> S2["主控：展示最终审查<br/>提醒用户合并"]
    S2 --> E["用户手工合并 PR<br/>本阶段任务完成"]
```

两条入口的差别只有一处：**用户明确说要动手时，planner 落库后不等确认** —— 一路 coder → reviewer 跑完；
只是描述需求时，方案出来先停下等他点头。

Review 结论只供用户判断，不是 PR 门禁。主控结合当前 work task、最近三个完整轮次、中断消息
和本轮目标决定是继续修改还是交付 PR。`create_pr` 只校验 `task_id`、最新 commit/head 与
branch/base，本身幂等：同分支已有未关闭 PR 就复用。每轮真正建成 PR 后，主控才把编号与
链接写进仓库记忆的「变更记录」（§六）。

---

## 五、coding 模式时序图（从用户访问到结束）

上面两张图看的是「有哪几条分支」；这张看的是**谁在什么时候找谁**（参与者从左到右）——
以「用户明确说要动手」那条路为例，一条竖线一个角色，全部落到实际调用上。

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户（浏览器）
    participant FE as 前端
    participant API as Gateway
    participant R as Redis
    participant W as Worker
    participant SVC as service
    participant MW as 中间件
    participant LLM as 主控模型
    participant SUB as 子智能体
    participant TOOL as 工具
    participant SBX as 沙箱
    participant DB as Postgres
    participant GIT as Gitee

    rect rgb(245, 245, 245)
    Note over U,GIT: ① 建会话（每个仓库一份活跃会话）
    U->>FE: 打开页面，填仓库地址 + 授权
    FE->>API: POST /sessions
    API->>DB: 写 sessions + repo（token 落库）
    API->>SBX: 后台建工作区（容器，约 10s）
    API-->>FE: session_id + workspace_status=pending
    FE->>API: 轮询 GET /sessions/{id}
    API->>SBX: ensure_runtime（重连 / 按需续期）
    API-->>FE: workspace_status=ready
    end

    rect rgb(245, 245, 245)
    Note over U,GIT: ② 发消息（SSE：断线不影响这一轮）
    U->>FE: 发送「按这个方案做 / 实施」
    FE->>API: POST /chat/{id}
    Note over API,DB: 同会话已有排队、执行或待处理中断时返回 409
    API->>DB: 脱敏并持久化 queuing 执行
    API->>R: 投递任务，失败后按原执行 ID 重试
    API->>DB: 确认入队后更新为 queued
    API-->>FE: 建立 SSE 订阅，等待输出事件
    W->>R: 领取任务
    W->>DB: 取得会话锁，认领为 running
    W->>SVC: 执行本轮
    end

    rect rgb(245, 245, 245)
    Note over U,GIT: ③ 开工前（意图、任务上下文、工具边界）
    SVC->>SVC: 意图分类（口令 → LLM → 回落）→ coding
    SVC->>DB: 写 user 记录（extra.intent=coding）
    SVC->>SBX: ensure_runtime
    SVC->>MW: 读已有的仓库记忆
    SVC->>DB: 读取当前 active work task
    SVC->>MW: 注入当前代码任务；按形态裁工具（越界调用当场拒）
    end

    rect rgb(245, 245, 245)
    Note over U,GIT: ④ 跑这一轮（模型 ↔ 工具，直到收尾）
    loop 模型 ↔ 工具循环（受 recursion limit 与循环守卫约束）
        SVC->>LLM: astream_events（系统提示 + 记忆 + 当前代码任务）
        LLM-->>SVC: 正文 / 工具调用
        SVC->>TOOL: 执行工具（脱敏、错误兜底）
    end
    SVC->>TOOL: openWorkTask(relation=same/new/unclear)
    TOOL->>DB: 新建或绑定 work task；续接时按目标 PR 安全同步
    SVC->>TOOL: get_unexecuted_plan（主控先查有没有可执行的方案）
    alt 有未执行的方案
        SVC->>SUB: task → coder
    else 没有
        SVC->>SUB: task → planner
        SUB->>DB: publishPlan 发布（awaiting_confirmation）
        Note over SVC,SUB: 用户确认实施后进入执行轮
        SVC->>SUB: task → coder
    end
    SUB->>SBX: 改文件 / 跑测试 / commit / push
    SUB-->>SVC: 回报 task_id、commit/head、changed_files、验证与本次摘要
    SVC->>DB: recordTaskSubmission（合并累计摘要）
    SVC->>SUB: task → reviewer
    SUB->>DB: save_review(stage=local，代码版本指纹 + findings)
    SUB-->>SVC: 回报改动、验证、findings、review_id
    SVC-->>U: 展示本地审查；提醒可继续修改或创建 PR
    U->>SVC: 明确点击 / 说「创建 PR」
    SVC->>TOOL: create_pr(task_id)（同分支已有未关闭 PR 则复用）
    TOOL->>DB: 读取 branch/base/latest pushed head
    TOOL->>GIT: 创建或复用 PR
    GIT-->>TOOL: PR 链接 + 编号
    SVC->>SUB: task → reviewer（最终 PR Diff）
    SUB->>DB: save_review(stage=pr)
    SUB->>GIT: comment_pr（同一份审查结论）
    SUB-->>SVC: 回报最终审查
    SVC-->>U: 展示审查结论并提醒合并；合并后本阶段完成
    end

    rect rgb(245, 245, 245)
    Note over U,GIT: ⑤ 收尾（先呈结论，再写记忆，最后平台打底与落库）
    SVC-->>W: ai 帧（审查结论）
    W->>R: 写入输出事件
    R-->>API: 读取输出事件
    API-->>FE: SSE 转发输出
    SVC->>DB: 平台按 PR 实况增量写 history/changes.md
    Note over SVC,DB: 主索引只更新平台维护的 PR 头行
    SVC->>MW: 轮末打底（按 Gitee 实况再刷一遍）
    SVC->>DB: 写 assistant 记录（正文 + 待办）
    SVC-->>W: 执行结束
    W->>DB: 持久化终态
    W->>R: 写入 done，确认任务
    R-->>API: 读取 done
    API-->>FE: SSE 转发 done
    FE-->>U: 渲染这一轮（正文 + 待办树 + 方案面板）
    end

    rect rgb(245, 245, 245)
    Note over U,GIT: ⑥ 之后（本轮已结束，这些是另外一轮）
    U->>FE: 点「终止」/ 刷新 / 删会话
    FE->>API: POST /cancel · GET /stream?execution_id=E&after=N · DELETE
    U->>GIT: 人工在 Gitee 上合并 PR
    Note over DB,GIT: 下一轮刷新时状态改成「已合并」
    U->>FE: 按评审意见继续改（coding）
    FE->>API: 新的一轮（同一套时序，形态同为 orchestrate）
    end
```

三点读图提醒：

1. **只有 ① 是「用户访问」**（建会话 + 沙箱），②～⑤ 是每一轮的重复动作；⑥ 里的三种操作各自是**独立请求**，
   不是这一轮的一部分。
2. `POST /chat` 建立 SSE 订阅。浏览器刷新会断开订阅，Worker 继续执行到 ⑤ 收尾。重连时用原 `execution_id` 和 `after` 续读。
3. **平台与模型各写哪部分**：③ 与 ⑤ 的「轮末打底」是平台在写（文件头 / PR 状态），④ 里主控的
   `create_pr` 与 ⑤ 里 `save_repo_memory` 是模型在写；coder 只负责 commit + push 与 submission
   数据 —— 分工见 §六。

> 同一张图另有一份 **draw.io 原生文件**：`docs/coding-sequence.drawio`（用 draw.io 直接打开即可编辑，
> 也可以另存为 `.drawio.svg` 嵌进文档）。它由 `scripts/make_drawio.py` 从同一份数据生成 —— 改图时
> 上面的 Mermaid 与那份 `.drawio` 一起改。

---

## 六、分叉：仓库记忆什么时候动

| 时机 | 谁做 | 动什么 |
| --- | --- | --- |
| 创建、关闭或定点读取 PR | 平台（`pull_tracking` / `repo_memory_sync`） | 增量更新这一条 PR 的本地状态和记忆 |
| coding **收尾** | 模型（文档级 `save_repo_memory`） | 主索引的基本信息/目录/架构摘要；缺口、约束、功能流程和时序 |

`plan` 回合入口不刷新 PR 记忆。显式读取 PR 时，按需记录该条 PR。

主索引只保留基本信息、语义目录、压缩架构和记忆目录；功能流程图、时序图、接口与历史在
子文档中按需加载。「当前缺口」用于判断下一轮该做什么；「变更记录」以 PR 为角度，
PR 没建成就不写这条。

---

## 七、失败与降级分支

| 情况 | 行为 | 在哪 |
| --- | --- | --- |
| 消息或澄清自填含凭据 | Gateway 在写入待投递记录前静默脱敏，Worker 在分类与记录前继续检查 | `server/chat_submission.py` / `server/turn/chat.py` |
| 同一会话已有排队、执行或未处理的中断 | 409，已有执行仍可继续订阅 | `api/routes/chat.py` / `AgentWorker` |
| 工作区建不出来 / 重连失败 | error 帧「代码工作区不可用」+ done（可点重试） | `ensure_runtime` |
| 目标 PR 查询失败 | 回报所请求的 PR 无法核对，活跃代码任务保留原状态 | `pull_tracking` / `openWorkTask` |
| 主导模型挂了 | 切兜底模型（`FALLBACK_PROVIDER`）；连续失败到阈值**熔断**，冷却期内不再撞主导 | `FallbackMiddleware` |
| 模型全败 | error 帧；原始异常只进日志（脱敏） | `_run_agent` |
| 同一工具同参数反复调用 | 先警告一次；再重复即本轮收尾 | `LoopGuardMiddleware` |
| 主控这一段没更新清单就要派子智能体 | 拦下本次 `task`，回一条可读理由；补一次 `write_todos` 后放行（每次派发都要有一段新的更新） | `DelegationGateMiddleware` |
| 工具越界（不该它用的工具 / 不该写的目录） | 调用被拒，回一条可读理由让模型换做法 | `BoundaryMiddleware` |
| Redis 暂不可用 | Gateway 退避补投仍为 `queuing` 的任务。输出暂时无法回放时，可在恢复后重连或读取已经落库的记录 | `server/job_delivery.py` / `server/stream_run_buffer.py` |
| Worker 失去执行者且执行仍为 `running` | 收尾为 `interrupted`，同步处理关联的待恢复中断，避免重放工具 | `server/execution_lifecycle.py` |
| 平台侧 DB 不可用 | 请求 500（不重试）；**注意**：连接超时目前是操作系统默认值，隧道断掉时一次请求可能挂 130 秒 | `db/engine.py` |
| 浏览器刷新 / 断网 | Worker 继续执行。用原 `execution_id` 和 `after` 续读，超出事件保留范围时重新加载会话记录 | `api/routes/chat.py` / `server/stream_run_buffer.py` |
| 用户点「终止」 | 任一 Gateway 可写入取消信号。持有任务的 Worker 取消本地执行，写入 `cancelled` 终态并发送取消标记的 `done` 帧，再确认队列任务 | `GatewayRunHub.cancel()` / `WorkerRunHub._watch()` |

---

## 八、涉及的文件（按流程顺序）

| 步骤 | 代码 |
| --- | --- |
| 建会话 / 会话列表 / 删会话 | `api/routes/sessions.py`、`session/manager.py` |
| 请求入口、统一投递和 SSE 订阅 | `api/routes/chat.py`、`server/job_delivery.py`、`server/gateway_runs.py` |
| 凭据脱敏、意图分类、分发、收尾 | `server/chat_submission.py`、`server/turn/*.py`（`HarnessService` 组合）、`server/intent.py` |
| 任务认领、执行、取消和输出 | `server/agent_worker.py`、`server/worker_runs.py`、`server/run_store.py` |
| 中间件（记忆 / 边界 / 委派闸门 / 循环守卫 / 兜底 / 脱敏） | `agent/middleware/*.py`、`infra/circuit.py` |
| 形态 → 提示词 / 工具 / 子智能体 | `agent/profiles.py`、`agent/prompts.py`、`tools/register.py` |
| 沙箱与工作区卷 | `sandbox/*.py` |
| 仓库记忆的写入口径 | `agent/middleware/memory.py`、`agent/middleware/memory_reconcile.py`、`tools/memory.py`、`docs/repo-memory-template.md` |
| 右侧栏「代码」面板（与沙箱解耦） | `infra/repo_cache.py`、`api/routes/repo.py` |
