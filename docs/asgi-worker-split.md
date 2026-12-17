# ASGI Gateway / Agent Worker 分离

Multi Worker 固定使用 PostgreSQL + Redis，并通过不同入口分别启动 Gateway 和 Agent Worker。两种角色不再通过环境变量切换。

## 进程角色

API 网关：

```bash
uv run --locked python -m ai_coding_harness.main
```

Gateway 负责 HTTP、SSE、认证、CSRF、普通业务 API、工作区准备接口和队列提交；
它不执行 Agent、不调用模型、不运行业务工具。工作区准备与连接仍由 Gateway-owned
`/workspace` API 完成，Agent 工具实际在 worker 中使用同一个沙箱。

Agent worker：

```bash
uv run --locked python -m ai_coding_harness.worker_main
```

Worker 不暴露 HTTP 端口，只消费 `RUN_JOB_STREAM`，执行 LangGraph / 模型 / 工具 / 沙箱，
并把事件写入共享 Redis Streams。

## Redis 数据

- `harness:agent-jobs`：Redis Stream，consumer group 为 `harness:agent-workers`；
- `harness:queued:<session>`：同一会话只允许一个待执行 job；
- `harness:active-job:<session>`：worker 心跳，防止长任务被误判为失效后重复领取；
- `harness:output:{<session>}:<execution_id>:frames/state/cancel`：按单次执行保存的输出和状态；
- `harness:output:{<session>}::latest`：会话当前最新轮次；
- `harness:run:<session>:lock`：执行权租约。

Worker 每 30 秒续一次 job heartbeat。进程崩溃后，pending message 在
`RUN_JOB_CLAIM_IDLE_MS` 与 active TTL 都过期后由其他 worker 领取。

## 一致性

- PostgreSQL 是会话、记录、work task、review、approval 和 checkpoint 的事实源；
- Redis 只承担队列、唤醒、帧流和租约；
- worker 每次执行 job 前重新加载模型配置和用户运行期设置；
- Gateway 读取 SSE 时只依赖 RunBuffer，不关心 job 最终由哪个 worker 执行；
- 新聊天响应带 `X-Run-ID` 和 `X-Execution-ID`。前者标识逻辑轮次，后者标识单次执行。前端使用 `execution_id` 和 `after` 精确续读。

## 扩容

```text
API gateway replicas: 按 SSE 连接数、文件描述符和网络扩容
Agent workers:        按 Redis Stream lag、模型并发和沙箱容量扩容
```

网关无状态，不需要 sticky session。一个会话仍由 Redis run lock 保证最多一个执行者。

## 与 Standalone 的边界

同级 `ai-coding-harness-standalone` 项目固定采用 WSL + SQLite。它用进程内 RunHub 分配并按 `run_id + after` 回放，不启动 Redis 或单独的 Worker。进程重启后从已落库聊天记录恢复，而不是从内存帧恢复。


## 统一中断和恢复

Git 审批、方案关闭、Skill 发布、凭证补录统一使用以下接口。用户澄清继续通过聊天提交。

- 查询待处理中断使用 `GET /sessions/{session_id}/interrupts/pending`。
- 提交恢复使用 `POST /sessions/{session_id}/interrupts/{interrupt_id}/resume`。
- 恢复响应返回 `run_id` 与 `execution_id`。中断前后保持同一个逻辑轮次，每次恢复分配独立执行编号。
- 订阅使用 `GET /chat/{session_id}/stream?execution_id=...&after=...`。

恢复决定和 `interrupt_deliveries` 投递记录在同一个 PostgreSQL 事务内提交，再向 Redis 投递。
凭证响应只保存引用，凭证值加密保存在 Redis。
Redis 暂不可用时接口返回 202，Gateway 每 3 秒扫描未完成投递并退避重试。
同一中断重复提交相同决定返回相同执行编号，冲突决定返回 409。
Redis 使用原子脚本去重恢复任务，避免发布成功但响应丢失后重复入队。
输出尚未准备好且投递记录仍在时，SSE 接口返回 425，前端等待后继续订阅同一个执行编号。

Gateway 同时扫描已到期的业务中断，无需用户刷新或打开页面，也无需启动沙箱。
到期决定通过同一队列恢复原检查点，由业务处理器完成安全拒绝和收尾。
Worker 准备失败会标记恢复失败。执行流已结束而中断状态尚未收尾时，扫描器补偿失败状态，避免重新执行工具。

旧 Git 审批和凭证补录 HTTP 恢复接口已移除，内部保留旧检查点记录适配。
部署前执行 `uv run alembic upgrade head`，并同步重启 Gateway 和 Worker。
Redis 消费组提供至少一次投递，外部工具仍应自行处理业务幂等性。
