# ASGI Gateway / Agent Worker 分离

Multi Worker 固定使用 PostgreSQL + Redis，并通过不同入口分别启动 Gateway 和 Agent Worker。两种角色不再通过环境变量切换。

## 进程角色

API 网关：

```bash
uv run --locked python -m ai_coding_harness.main
```

Gateway 负责 HTTP、SSE、认证、CSRF、普通业务 API、工作区准备和队列提交。`GatewayRunHub` 负责发布任务、查询执行状态、订阅输出和发送取消信号。待处理澄清与中断由 HTTP 路由直接查询 `HarnessService`。Gateway 的 `/workspace` 接口准备工作区，Worker 执行工具时连接同一个沙箱。

Agent worker：

```bash
uv run --locked python -m ai_coding_harness.worker_main
```

`AgentWorker` 消费 `RUN_JOB_STREAM`，管理 Redis 执行租约和 Watchdog，并确认消息。`WorkerRunHub` 管理本地执行、跨 Gateway 取消监听和退出清理，运行 LangGraph、调用模型与工具，并把事件写入共享 Redis Streams。

## Redis 数据

- 默认 Redis Stream 为 `harness:agent-jobs`，消费者组为 `agent-workers`。名称分别由 `RUN_JOB_STREAM`、`RUN_JOB_GROUP` 配置。
- `harness:queued:<session>` 保存当前入队任务的执行 ID。确认任务时按执行 ID 清理，迟到的确认不会清除下一次执行的标记。
- `harness:active-job:<session>` 保存 Worker 消费心跳，用于延迟重领仍活跃的任务。
- `harness:chat:<execution_id>` 和 `harness:resume:<execution_id>` 用于投递去重。
- `harness:output:{<session>}:<execution_id>:frames` 保存单次执行的输出事件，由第一条事件创建，末尾以 `done` 结束。`RUN_BUFFER_TTL_SECONDS` 和 `RUN_BUFFER_MAX_FRAMES` 限制可回放范围。
- `harness:output:{<session>}:<execution_id>:snapshot` 保存当前恢复快照及其最后覆盖帧号 `last_seq`。写帧的同一 Lua 脚本同步更新快照和帧号，不为每帧另建快照。相邻模型文本按最多 8KB 合并，工具及子树边界保留，待办和用量等状态保留最新值。快照 TTL 与输出流一致，每次写入时刷新。
- `harness:output:{<session>}::latest` 索引最近写出事件的执行，`harness:output:{<session>}:<execution_id>:cancel` 传递取消信号。
- `harness:run:<session>:lock` 保存 Redis 会话执行租约。每次获取使用独立的所有权凭证，续期和释放会原子校验该凭证。

Worker 每 30 秒续一次 job heartbeat。进程崩溃后，pending message 在
`RUN_JOB_CLAIM_IDLE_MS` 与 active TTL 都过期后由其他 worker 领取。

## 一致性

1. Gateway 在 PostgreSQL 的 `execution_runs` 写入 `queuing` 和待投递参数。事务提交后，`job_delivery.deliver()` 将 Chat 或 Resume 任务统一交给 `GatewayRunHub.publish_job()`。Redis 确认入队后转为 `queued`，并清理待投递参数。Redis 临时不可用时，Gateway 每 3 秒扫描到期记录，按退避时间用原执行 ID 重试。
2. Worker 先获取 Redis 会话执行租约，再核对 PostgreSQL 中的会话、逻辑轮次、执行 ID 和任务类型。通过校验后，将 `queuing` 或 `queued` 条件更新为 `running`。前一种情况覆盖 Redis 已接收任务、Gateway 尚未收到确认的窗口。Worker 随后重载运行配置并加载会话。
3. Watchdog 每隔 TTL 的四分之一续期。`RUN_LOCK_TTL_SECONDS` 默认 120 秒，对应 30 秒续期间隔。临时连接故障可在距上次成功获取或续期请求起点的四分之三 TTL 内重试。确认丢锁或超过该期限时，Worker 停止执行并保留队列消息待重领。消费心跳用于控制 Redis Stream 的重领时机，执行租约用于保证会话互斥。
4. Worker 提交数据库终态后发送 `done`，释放执行租约，再 ACK。重领时，终态消息直接确认。对于失去执行者的 `running` 记录，Worker 重领和 Gateway 扫描都需先获取同一把租约，再按数据库状态收尾为 `interrupted`，避免重放可能已经执行的工具。Gateway 扫描跳过仍有持有者的会话，记录状态已变化时条件更新也会跳过。
5. SSE 订阅使用 `execution_id` 和 `after`。任务排队时，Gateway 可依据数据库状态等待首帧。刷新时先获取快照和 `last_seq`，再从下一帧续读。输出超出 Redis 保留窗口后重新获取快照并替换当前消息，再续传后续帧。
6. 任一 Gateway 可按执行 ID 写入 Redis 取消信号。持有任务的 Worker 收到信号后停止执行，提交 `cancelled` 并写出带取消标记的 `done` 帧，再 ACK 队列消息。断开的客户端可通过另一台 Gateway 按原执行 ID 和游标续读。

新聊天响应通过 `X-Run-ID` 标识逻辑轮次，通过 `X-Execution-ID` 标识单次执行。执行审计按单次执行记录，QA 可按逻辑轮次聚合。

## SSE 快照恢复

前端刷新、重新打开活动会话和审批恢复时，先请求 `GET /chat/{session_id}/snapshot?execution_id=...`。响应包含 `run_id`、`execution_id`、`last_seq`、`record`、`events`、`status` 和 `done`。接口按会话权限及执行所属关系校验访问，并禁止缓存响应。

`record` 是审批恢复前已经持久化的基础消息，`events` 是本次执行截至 `last_seq` 的展示投影。前端以二者替换同一 `run_id` 的消息，再用 `after=last_seq` 建立 SSE 订阅，并将消费游标初始化为该帧号。消息仍按逻辑轮次合并，每次审批恢复分配新的 `execution_id`，帧号从新的执行重新开始。

- 普通断线和未收到 `done` 的 EOF 按最后成功应用的帧号持续重试，退避上限为 5 秒。重复帧跳过，成功解析并应用后才推进游标。
- `stream_expired`、HTTP 410、序号缺口或损坏帧触发重新获取快照。旧快照及尚未渲染的分片会一起清除，避免新旧内容重复。
- Redis 临时连接故障使用 `stream_unavailable` 或 HTTP 503，前端继续重试。切换会话、退出登录或取消订阅会停止请求和等待。
- 完成、取消或审批暂停的快照直接收尾，无需再次连接 SSE。暂停快照仅有 PG 消息时，前端补查待处理中断并显示审批入口。
- 旧 Worker 生成的输出、缺帧标记或快照已过期时，可能没有完整的 Redis 快照。此时返回 PG 消息和 `last_seq=null`。前端每 2 秒重新查询快照，直到获得完整游标或执行终态，不把 Redis 当前尾号附到 PG 周期快照上。

Redis Stream 仍默认只保留 2000 帧。恢复快照独立于这个裁剪窗口，保存当前执行的恢复内容，内存随输出内容增长，需要监控 Redis 容量。PG 继续周期保存和最终落库，保存节奏不变。直播队列故障会尽力标记恢复快照不完整，停止直播后 Agent 继续执行和落库。

本次 SSE 改造无需新增数据库迁移。Gateway、Worker 和前端应使用配套版本发布。发布前已开始且没有完整 Redis 投影的执行会走 PG 兼容路径，历史消息无需批量转换。

## 扩容

```text
API gateway replicas: 按 SSE 连接数、文件描述符和网络扩容
Agent workers:        按 Redis Stream lag、模型并发和沙箱容量扩容
```

Gateway 实例共享 PostgreSQL 和 Redis，SSE 可以接到任一实例。执行互斥和续期由 Redis 提供，PostgreSQL 连接池按业务读写和检查点访问的并发量规划。Gateway 的会话变更仍使用 PostgreSQL 事务级锁，保护归档、销毁和提交等操作之间的竞争。

## 与 Standalone 的边界

同级 `ai-coding-harness-standalone` 项目固定采用 WSL + SQLite。它用进程内 RunHub 分配并按 `run_id + after` 回放，不启动 Redis 或单独的 Worker。进程重启后从已落库聊天记录恢复，而不是从内存帧恢复。


## 统一中断和恢复

Git 审批、方案关闭、Skill 发布、凭证补录统一使用以下接口。用户澄清继续通过聊天提交。

- 查询待处理中断使用 `GET /sessions/{session_id}/interrupts/pending`。
- 提交恢复使用 `POST /sessions/{session_id}/interrupts/{interrupt_id}/resume`。
- 恢复响应返回 `run_id` 与 `execution_id`。中断前后保持同一个逻辑轮次，每次恢复分配独立执行编号。
- 订阅使用 `GET /chat/{session_id}/stream?execution_id=...&after=...`。

恢复决定和 `execution_runs` 的 `queuing` 记录在同一个 PostgreSQL 事务内提交，再与普通聊天一起向 Redis 任务队列投递。
凭证响应只保存引用，凭证值加密保存在 Redis。
Redis 暂不可用时接口返回 202，Gateway 每 3 秒扫描未完成投递并退避重试。
同一中断重复提交相同决定返回相同执行编号，冲突决定返回 409。
Redis 使用原子脚本按执行 ID 去重普通聊天和恢复任务。
执行仍为 `queuing` 时，SSE 重连返回 425，前端等待后继续订阅同一个执行编号。已入队的执行可以直接建立 SSE 连接等待首帧。

Gateway 同时扫描已到期的业务中断，无需用户刷新或打开页面，也无需启动沙箱。
到期决定通过同一队列恢复原检查点，由业务处理器完成安全拒绝和收尾。
Worker 准备失败时会更新执行和关联中断。扫描器根据数据库执行终态补偿未收尾的中断。

## 部署与迁移

执行锁改造沿用现有数据库结构。Worker 现在要求队列任务包含 `kind`、`session_id`、`run_id` 和 `execution_id`，并能关联到 PostgreSQL 执行记录。旧版顶层 `choice` 和单 ID 任务已停止支持。

从旧版本升级时，暂停新的 Chat 和 Resume 请求，保留旧 Gateway 和 Worker 直到待投递记录和队列任务处理完毕。检查 `execution_runs` 中的 `queuing`、`queued`、`running` 记录与 Redis 消费者组的积压和 pending，再停止旧进程。以同一版本启动 Gateway 和 Worker，并检查普通聊天、恢复、续传和取消。若数据库还未迁到统一中断版本，先按下列步骤处理审批和数据库迁移。

1. 暂停接收新聊天，保留旧 Gateway 和 Worker 处理已接收任务及待决审批。迁移前处理完依赖 `git_approvals` 的旧 Git 审批。迁移 `e307c8a9156b` 会删除该表，旧审批只留有 LangGraph checkpoint 时也无法恢复。
2. 停止接收恢复请求，并停止旧 Gateway 和 Worker。核对目标数据库与 Alembic 版本，备份现有数据，然后运行 `uv run alembic upgrade head`。
3. 使用同一版本启动 Gateway 和 Worker，并发布配套前端。验证普通聊天、审批恢复、待投递重试、SSE 续读和取消。

`a17f042b0c61` 保留历史审计记录及事件关联，并增加单次物理执行字段。`b26e05c1d742` 将旧 `interrupt_deliveries` 中待投递的恢复任务迁入 `execution_runs` 后删除旧投递表。回退前需排空处于 `queuing` 的普通聊天。旧 Git 审批表的降级仅重建表结构。

Redis 任务队列使用消费者组提供至少一次投递。生产环境应持久化 Redis 任务队列，确保 Redis 重启后仍保留已确认入队的消息。工具存在外部副作用时，仍需具备业务幂等性。

## 验证环境

后端回归使用专用 PostgreSQL 测试库和隔离 Redis。将 `TEST_DATABASE_URL` 指向库名以 `_test` 结尾的 PostgreSQL 数据库，将 `HARNESS_TEST_REDIS_URL` 指向 Redis 测试实例，然后执行 `uv run --locked pytest tests`。可指定 `tests/test_execution_lock.py tests/test_stream_run_buffer.py` 验证会话互斥、续期、丢锁回收、跨 Gateway 取消和 SSE 续传。

前端在 `frontend` 目录执行 `npm test` 和 `npm run build`。
