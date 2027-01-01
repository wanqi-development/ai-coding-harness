# 业务流程图：从新建会话到一轮结束

这张图回答一个问题：**用户按下「发送」之后，系统里到底发生了什么、在哪些地方分叉**。
图的依据是代码本身（每一步末尾都标了落在哪个文件），不是设计意图 —— 改流程时请连同本文一起改。

> 渲染：下面用的是 Mermaid。在 Gitee 仓库页、VS Code（装 Mermaid 插件）或支持 Mermaid 的
> Markdown 阅读器里能直接看图；纯文本环境读源码也是完整的。

---

## 一、总览

```mermaid
flowchart TD
    A1["① 前端选择会话"] --> A2{"使用已有会话？"}
    A2 -->|"是"| A3["加载已授权的会话"]
    A2 -->|"否"| A4["创建会话并登记授权仓库"]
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
    C3 --> E0["⑤ profile_for(intent) → 形态<br/>QA / Plan / Coding 核对已登记 PR 状态<br/>并行比较目标提交，按需注入记忆"]
    E0 --> E4
    E4["按角色固定工具，调用时核验边界<br/>越界调用直接拒"]
    E4 --> E5["astream_events：模型 ↔ 工具 循环<br/>(循环守卫 / 错误兜底 / 脱敏)"]
    E5 -->|"发生业务中断"| P0["保存中断与 checkpoint，本次执行以 paused 收尾"]
    P0 --> P1["用户提交决定或 Gateway 处理到期"]
    P1 --> P2["沿用 run_id，创建新的恢复 execution_id"]
    P2 -->|"同事务写入决定和 queuing 记录"| BD
    B7 -->|"恢复任务：从原 checkpoint 继续"| E5
    E5 -->|"继续执行"| F1{"本轮形态挂子智能体？<br/>(coding)"}
    F1 -->|"挂：派子智能体"| F2["按需委派 planner、coder 或 reviewer"]
    F1 -->|"不挂"| F3["主控自己干：<br/>qa 问答 / 解释 / 排查，或 plan 出方案"]

    F2 --> G0
    F3 --> G0
    G0["⑥ 把正文与待办落库（assistant 记录）"] --> Z5["Worker 写数据库终态，发送 done，释放租约并确认队列任务"]

    Z5 -.-> H1{"⑦ 用户接下来做什么"}
    H1 -->|"继续问"| B0
    H1 -->|"点「终止」"| H2["POST /sessions/{id}/cancel<br/>取消 task + 中断标记（不产 error 帧）"]
    H1 -->|"刷新 / 断线重连"| H3["GET /chat/{id}/stream?execution_id=E&after=N<br/>从同一次执行的事件游标继续"]
    H1 -->|"删会话"| H4["DELETE /sessions/{id}<br/>取消运行 + 销毁沙箱 + 库里标 destroyed"]
    H1 -->|"在 Gitee 上合并 PR"| H5["下一轮按仓库核验 PR，全仓合并后任务进入 merged<br/>(合并永远由人工做)"]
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
| `TurnGraphRunner` | 消费 LangGraph 流，并发送工具、计划、审查和实时用量事件。工具调用按目标解析资源，不产生内部绑定中断。需要用户决定时先绑定中断及恢复上下文，再发送审批事件。 |
| `TurnOutputCheckpoint` | 按逻辑轮次 ID 定时保存输出，只在内容有变化时写入。审批暂停时先等待定时任务退出，再强制保存暂停快照，随后发送暂停的 `done`。 |
| `TurnFinalizer` | 完成时保存助手记录、澄清、用量和变更信息，再依序发送正文或澄清、变更及最终用量事件。取消、异常和执行限制触发的中断按各自路径保存已生成的内容。 |

恢复执行时，图从原检查点继续，结果沿用同一逻辑轮次的助手记录。业务中断的审批事件由 Gateway 转成 SSE `interrupt` 帧。

---

## 二、分叉：意图怎么定

分类器结合当前消息与最近对话判断真实意图，PR 状态不改变候选形态。目标不明确时由 QA 核对上下文，必要时澄清。正式审查与修复归 Coding，单独查询评论归 QA。交接沿用本轮授权与失败次数，详见[角色职责](intent-routing.md)。

### 多步澄清

1. 澄清弹窗逐步收集回答。点击预设选项会自动前进，点击「其他」会展开输入框。去除首尾空白后的自填内容须为 1 至 2000 个字符。返回上一步可继续编辑，确认页展示当前选定的全部回答。
2. 前端随 `clarification_id` 一次提交全部 `answers`。每项包含 `step_id` 以及预设下标 `choice` 或自填文本 `other`。
3. Gateway 在写入 `queuing` 记录前静默脱敏 `message` 和 `answers[].other`。正常受理响应不携带匹配提示，聊天输入区和自填区域始终显示固定凭据提示。任务重试只使用脱敏后的载荷。
4. Worker 核对步骤、消费待澄清记录，并按步骤顺序把回答合并进原始消息。首步选预设时沿用绑定意图，首步自填时用合并后的消息重新识别意图。普通聊天和业务中断恢复仍沿用各自的入口。

`qa` 对仓库工作区只读、不改变 PR，按需读取平台发布的共享记忆。

形状与工具子集（`agent/profiles.py` + `tools/register.py`）：

| 意图 | 形态 | 子智能体 | 主控特有的工具 |
| --- | --- | --- | --- |
| `qa` | `qa` | —— | 无需绑定任务。用 `listPlanRepositories` 定位基础副本，`getWorkTask` 定位本会话有权读取的已有任务。可用时查询 PR、读取仓库记忆，可写 tmp 取证台账 |
| `plan` | `plan` | —— | PR 只读、`read_repo_memory`、方案 CRUD；不写仓库记忆 |
| `coding` | `orchestrate` | planner / coder / reviewer | PR 工具、work task 工具、按用户明确要求刷新或重建仓库记忆。`create_pr` 只在主控 |

---

## 三、PR 同步与任务冲突

主控通过 `getWorkTask` 核对任务。`openWorkTask` 按方案或 PR 归属复用任务，独立文档变更新建任务。独立 Git 操作只复用已有任务。按方案编号打开时同步仓库范围并确认待确认方案，其他方式不推进方案状态。详见[任务工作区方案](task-workspace-design.md)。

### Git 中断审批

系统独占任务分支、工作树、引用、上游和远端的管理权。`BoundaryMiddleware` 检查模型通过 `execute` 发出的 Git 命令。组合命令中的任一操作被禁止，整条命令都会被拒绝。

| 判定 | 典型操作 | 执行方式 |
| --- | --- | --- |
| 允许 | 只读查询、获授权的暂存和提交、合并、挑选或撤销提交、普通任务推送 | 仍受角色和任务授权限制。推送显式指定 `origin` 和唯一的登记分支，例如 `git push origin HEAD:refs/heads/<任务分支>` |
| 需审批 | `reset --hard`、强制清理、`checkout -- <路径>`、`restore`、`commit --amend`、`push --force-with-lease` | 先保存 Git 审批快照，暂停后等待一次性决定。带租约推送必须单独执行，远端实际提交须与跟踪引用一致且包含在本地历史中 |
| 禁止 | 分支增删、切换或改名，游离 HEAD，管理工作树，改写引用或配置，`pull`、`rebase`、裸强推、删除远端分支、批量或镜像推送 | 直接拒绝，用户审批无法豁免 |

只允许从 `origin` 抓取，不接受指定本地写入目标的 refspec。系统检查绑定目录、仓库身份及远端配置，并拒绝可识别的 Git 环境覆盖、路径重定向及直接改写 Git 元数据的命令。命令解析不能证明任意脚本、构建工具或 Git 钩子的内部行为，也不能消除核验与执行间的外部并发修改。沙箱负责进程和文件系统隔离。执行后发现异常时保留现场，已发生的副作用不会自动撤销。

分支漂移时只能申请[系统安全切回](workspace-directories.md#任务分支核验与切回)。恢复工具复用 Git 审批界面，用户确认仅授权这次切回，不授权重放原操作。

并行中断分别按审批编号绑定仓库。相同审批与图中断仍在等待时更新恢复快照，已消费的同一决定可幂等核验。补充环境变量后恢复原调用。沙箱执行时若断连，不自动重发命令，下一条命令才尝试恢复连接。审计使用沙箱返回的 `exit_code`，不从输出文本推断。

Git 审批仅提供允许和拒绝，不提供关闭方案或终止本轮选项。关闭方案由 deletePlan 独立发起确认，使用普通中断恢复流程，不与 Git 审批联动。

前端通过统一中断接口提交决定。决定与新的 `execution_runs` 记录一并提交到 PostgreSQL，恢复继续使用原 `run_id`，并分配新的 `execution_id`。
Gateway 将 `ResumeJob` 发往与普通聊天共用的 Redis 队列。Worker 据数据库认领，再从 LangGraph 检查点继续原工具调用。刷新页面时，前端查询待处理中断并按恢复执行的 `execution_id` 订阅。审批超时由 Gateway 提交到期决定，投递失败沿用同一个执行 ID 自动重试。
完整接口和恢复机制见 [Gateway / Worker 分离](asgi-worker-split.md#统一中断和恢复)。

---

### 工作区访问顺序

```mermaid
flowchart TD
    A[核验用户、会话和目标仓库权限] --> B{调用目的}
    B -->|查询 PR 或评论、回评、关闭 PR| P[只调用平台接口]
    B -->|QA 查看指定任务| Q[核对任务归属、真实路径与 Git 身份]
    Q --> R[只读本地文件或 Git 信息]
    B -->|分析基础代码| S[按轮同步只读基础副本]
    S --> T{是否有本地改动}
    T -->|无| U[读取前后核验版本]
    T -->|有| W[告知文件用途与重建目标]
    W -->|告知成功且现场安全| X[仅重建基础副本] --> U
    B -->|Coding 访问任务| C{任务仓库已准备}
    C -->|否| D[核验新版记录与固定基线后首次准备]
    C -->|是| E[仅复用原目录，缺失或身份异常时停止]
    D --> F{关联 PR}
    E --> F
    F -->|是| G[核验来源历史和本地进度]
    G -->|相同、领先或安全快进后| H[按授权实施]
    G -->|落后且有改动或分叉| I[保留现场，限制写入]
    F -->|否| H
```

平台工具的范围见[纯平台操作](pull-request-registry.md#纯平台操作与工作区边界)。创建 PR、准备正式审查和修复分别走交付、审查快照和任务工作区路径。分叉、冲突、审批恢复和来源变化按[来源同步规则](pull-request-registry.md#4-用户向-pr-追加提交)处理。

## 四、Coding 的编排环路

```mermaid
flowchart TD
    U[用户请求] --> R{处理范围}
    R -->|新功能或独立问题| P[Plan 发布方案并等待确认]
    P -->|后续轮次授权实施| O[按方案编号打开任务，待确认转 pending]
    R -->|授权重试| T[按方案编号打开原任务，保持 failed]
    R -->|已有任务或独立文档| D[打开对应任务]
    O --> K[维护待办并委派 Coder]
    T --> K
    D --> K
    K --> W[按需核验任务工作区及 PR 来源]
    W -->|方案实施| S[领取步骤后进入 executing]
    S --> A[实施、验证并回写步骤]
    W -->|独立任务| A
    A -->|方案步骤全部验收| Z[方案 done]
    A -->|全仓无可继续的步骤且有失败| F[方案 failed]
    A -->|请求审查| V[委派只读 Reviewer]
    R -->|只审查 PR| V
    A -->|用户授权交付| G[分项提交，推送前复核来源和审批版本]
    G --> B[主控按授权创建或复用 PR]
    V --> H[保存报告并按授权回评]
    B --> M[外部合并后由后续轮次同步]
```

系统核验权限与仓库边界。用户授权范围由模型判断。审查不自动授权修复、评论或推送。`updatePlanStatus` 仅供规划角色发布草稿。方案执行状态由[步骤调度](plan-scheduling.md)决定，任务合并条件见[任务工作区设计](task-workspace-design.md)。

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
    Note over U,GIT: ① 建会话（关联一个或多个授权仓库）
    U->>FE: 打开页面，填仓库地址 + 授权
    FE->>API: POST /sessions
    API->>DB: 创建会话并登记授权仓库绑定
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
    SVC->>GIT: 并行核验已登记 PR 与目标分支 SHA
    SVC->>DB: 分仓保存 PR 状态，独立发布变更的仓库记忆
    SVC->>MW: 按需初始化并读取可信主索引
    SVC->>DB: 读取会话仓库与本轮上下文
    SVC->>MW: 按角色加载工具，调用时核验目标
    end

    rect rgb(245, 245, 245)
    Note over U,GIT: ④ 跑这一轮（模型 ↔ 工具，直到收尾）
    loop 模型 ↔ 工具循环（受 recursion limit 与循环守卫约束）
        SVC->>LLM: astream_events（系统提示 + 记忆 + 当前代码任务）
        LLM-->>SVC: 正文 / 工具调用
        SVC->>TOOL: 执行工具（脱敏、错误兜底）
    end
    SVC->>TOOL: openWorkTask(target)
    TOOL->>DB: 创建或复用任务，按方案打开时同步仓库范围
    opt 已授权且按方案编号打开待确认方案
        TOOL->>DB: 同一事务进入 pending
        TOOL-->>U: 提交后发送 plan_changed
    end
    SVC->>SUB: 维护待办后委派 Coder
    SUB->>SBX: 按需准备目标仓库并核验来源
    loop 方案步骤
        SUB->>TOOL: recordPlanStep(running) 或 resume
        TOOL->>DB: 领取与启动原子提交，恢复沿用原尝试
        SUB->>SBX: 修改、验证，按授权提交
        SUB->>TOOL: 携令牌回写 done 或 failed
        TOOL->>DB: 汇总全仓步骤，更新方案状态
    end
    opt 用户授权推送
        SUB->>SBX: 核对来源和审批后推送
    end
    SUB-->>SVC: 回报 task_id、commit/head、changed_files、验证与本次摘要
    SVC->>DB: 自动登记已核验的 Git 提交
    SVC->>SUB: task → reviewer
    SUB->>DB: save_review(stage=local，代码版本指纹 + findings)
    SUB-->>SVC: 回报改动、验证、findings、review_id
    SVC-->>U: 展示本地审查；提醒可继续修改或创建 PR
    U->>SVC: 明确点击 / 说「创建 PR」
    SVC->>TOOL: create_pr(task_id)（同分支已有未关闭 PR 则复用）
    TOOL->>DB: 读取 branch/base/latest pushed head
    TOOL->>GIT: 创建或复用 PR
    GIT-->>TOOL: PR 链接 + 编号
    TOOL->>SVC: 同步本轮任务对应仓库的 PR 信息
    SVC->>SUB: task → reviewer（最终 PR Diff）
    SUB->>DB: save_review(stage=pr)
    SVC->>GIT: 按授权 comment_pr，核对目标及审查编号
    SUB-->>SVC: 回报最终审查
    SVC-->>U: 展示审查结论，各仓 PR 全部合并后任务完成
    end

    rect rgb(245, 245, 245)
    Note over U,GIT: ⑤ 收尾（输出结论并落库）
    SVC-->>W: ai 帧（审查结论）
    W->>R: 写入输出事件
    R-->>API: 读取输出事件
    API-->>FE: SSE 转发输出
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
    Note over DB,GIT: 下一轮按仓库核验 PR，全仓合并后任务进入 merged
    U->>FE: 按评审意见继续改（coding）
    FE->>API: 新的一轮（同一套时序，形态同为 orchestrate）
    end
```

三点读图提醒：

1. **只有 ① 是「用户访问」**（建会话 + 沙箱），②～⑤ 是每一轮的重复动作；⑥ 里的三种操作各自是**独立请求**，
   不是这一轮的一部分。
2. `POST /chat` 建立 SSE 订阅。浏览器刷新会断开订阅，Worker 继续执行到 ⑤ 收尾。重连时用原 `execution_id` 和 `after` 续读。
3. **共享记忆由平台发布**。主控负责交付和响应明确的手动刷新请求，Coder 的任务提交只影响工作区与提交回执。普通收尾不写共享记忆。

> 同一张图另有一份 **draw.io 原生文件**：`docs/coding-sequence.drawio`（用 draw.io 直接打开即可编辑，
> 也可以另存为 `.drawio.svg` 嵌进文档）。它由 `scripts/make_drawio.py` 从同一份数据生成 —— 改图时
> 上面的 Mermaid 与那份 `.drawio` 一起改。

---

## 六、分叉：仓库记忆什么时候动

| 时机 | 谁做 | 动什么 |
| --- | --- | --- |
| 首次需要仓库上下文 | 平台 | 从配置的 PR 目标分支固定提交生成索引与详情 |
| 新用户轮次 | QA、Plan、Coding | 并发核验已有发布的仓库。能唯一识别的 Coding 手动刷新目标留给显式工具处理 |
| 查询、创建或关闭 PR | 平台 | 只同步 PR 事实 |
| 用户明确要求刷新 | Coding 主控 | 同步等待，已有发布优先增量，无发布则初始化。仅明确要求全量重建时传 `force_rebuild=true` |
| 记忆面板 | 只读接口 | 读取最新发布内容，未初始化时显示空态 |
| 审批恢复、普通收尾 | 平台 | 不重复轮首检查，不发布工作树中的修改 |

同一轮按仓库共享执行结果。刷新失败后，本轮继续使用可核验的同分支旧版并提示时效。若没有可信旧版，直接核验代码。新用户消息可再次触发刷新。详见[仓库记忆刷新设计](repository-memory-design.md)与[验收清单](repository-memory-acceptance.md)。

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
| 工具越界（不该它用的工具 / 不该写的目录） | 调用被拒，返回结构化失败事实 | `BoundaryMiddleware` |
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
| 仓库记忆的写入口径 | `server/turn/pull_sync.py`、`server/repository_memory.py`、`tools/memory.py`、`docs/repository-memory-design.md` |
| 右侧栏「代码」面板（与沙箱解耦） | `infra/repo_cache.py`、`api/routes/repo.py` |
