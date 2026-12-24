# Token 估算、校准和回放

设置 `TOKEN_ESTIMATION_MODE=shadow` 后，Worker 在 `TOKEN_USAGE_SHADOW` 日志中记录实际发送请求的旧估算、`estimate` 中的本地估算和网关用量。Agent 调用还可在 `preflight.estimate` 查看压缩层准备发送的请求预估。此时请求已包含角色技能目录。模型切换和部分输出工具转换发生在预估之后，排查误差时应以最终尝试的 `estimate` 与 `usage` 配对。压缩判断继续使用原有计数器。生产默认模式为 `legacy`。

## 选择本地分词器

| 模型 | 本地资源 |
|---|---|
| GPT | 通过锁定版本的 tiktoken 查找已知模型编码，支持 `cl100k_base` 和 `o200k_base` |
| Gemini | 为具体模型安装经过验证的 SentencePiece `.model` 或 Hugging Face `tokenizer.json` |
| DeepSeek | 为具体模型安装 `tokenizer.json`，可同时提供对应版本的 Chat Completions 模板 |
| Kimi | 使用通用 `o200k_base`，结果标记为低置信度 |
| Qwen | 为具体模型安装 `tokenizer.json`，可同时提供对应版本的 Chat Completions 模板 |

GPT 与 Kimi 的词表可由运维预先放到 `TOKEN_ESTIMATION_ENCODING_DIR`。文件名分别为 `cl100k_base.tiktoken`、`o200k_base.tiktoken`。未设置该目录时可读取 tiktoken 已有的本地缓存。程序加载词表前校验上游固定 SHA-256。专用资源不可用时尝试通用编码，再使用独立字符估算。

Gemini、DeepSeek 和 Qwen 的资源需要 `local-tokenizers` 扩展依赖。在准备环境时运行 `uv sync --locked --extra local-tokenizers`，并将已校验、本机可访问的资源写入清单。模板使用本地 Jinja 沙箱渲染。只应部署与实际模型和网关相匹配的已验证资源。资源变更后重启 Worker，以重新读取清单与缓存。

```dotenv
TOKEN_ESTIMATION_MODE=shadow
TOKEN_ESTIMATION_MANIFEST=/opt/model-tokenizers/models.toml
TOKEN_ESTIMATION_ENCODING_DIR=/opt/model-tokenizers/tiktoken
```

清单里的 `models` 表以完整模型 ID 为键。以下示例中的版本和 SHA-256 需替换为已验证资产的实际值。路径可相对清单文件。

```toml
[models."Qwen/Qwen3-8B"]
family = "qwen"
revision = "<verified artifact revision>"
file = "qwen3-8b/tokenizer.json"
sha256 = "<tokenizer SHA-256>"
template = "qwen3-8b/chat_template.jinja"
template_sha256 = "<template SHA-256>"
# 为特定网关配置等价的实际返回 ID 时，可加入以下字段。
# gateway_id = "<gateway_id from TOKEN_USAGE_SHADOW>"
# aliases = ["qwen3-local"]
```

Gemini 和 DeepSeek 使用同一清单格式，分别设置 `family = "gemini"` 和 `family = "deepseek"`。仅设置 `file` 和 `sha256` 时使用请求分项计数。DeepSeek 和 Qwen 在缺少 Chat Completions 模板时标记低置信度。别名必须有 `gateway_id`，同名模型的不同网关与调用协议各有独立的校准键。

## 读取结果

- `component_tokens` 记录历史、系统与开发者消息、工具和结构化输出的估算。渲染本地聊天模板时，`template_adjustment` 是整份模板计数对分项和的修正，可为负数。
- `coverage = "partial"` 表示请求含多模态、隐式历史或服务端动态工具。低置信度、资源降级、分词器和计数规则版本也会随样本记录。
- `ratio`、`margin`、`sample_count` 和 `profile_version` 标记发送时使用的校准状态。旧估算保留在原日志字段。两者都可与网关的实际输入比较。
- 估算只读取本地资源。日志只保留计数和必要的路由标识。配置文件和分词器资产由运维随 Worker 环境管理。

可通过 `uv run --no-sync python scripts/benchmark_token_estimation.py --encoding-dir <目录>` 比较请求估算和重叠候选切片耗时。脚本的内存指标为 Python 分配峰值。

## PostgreSQL 校准

迁移 `9f1b7d3e2a64` 创建 `token_usage_samples` 和 `token_calibration_profiles`。启用 Worker 的 `shadow` 之前，需要由部署流程应用迁移。Worker 使用现有数据库连接池后台写入。每个调用尝试按 `attempt_id` 去重，样本只保存 Token 计数、发送时的估算和 Profile 版本、用量来源、时间及必要的模型标识。

学习窗口按调用完成时间和数据库记录 ID 倒序保留最近 **50 条有效样本**。原始估算至少 1000 Token 且实际输入大于零才进入窗口。缺失用量、失败、取消、部分覆盖等样本可在表中查看，`eligible` 为 false。低置信度但完整的后备分词结果有自己的校准键。

| 已有有效样本 | 发送时比例 | 低估余量 |
|---|---|---|
| 0～4 | 1 | 25% |
| 5～19 | Σ实际输入 / Σ原始估算 | 25% |
| 20～50 | Σ实际输入 / Σ原始估算 | 窗口内低估残差的 P95 |

同一个校准键在事务内用行锁串行更新。进程内缓存只发布已提交的版本。Worker 在首次访问或缓存超过 60 秒时排队读取最新 Profile，请求可用冷启动值或已有快照继续执行。数据库暂时不可用时仍出影子估算和日志。后台队列满或关闭超时会记录丢弃计数。可在 Worker 日志中按 `TOKEN_CALIBRATION` 查找写入、刷新和排队异常。

切回 `legacy` 即可停用采集与持久化，表中已有记录可保留。样本历史暂无自动清理。后续设置保留策略时，每个校准键至少保留当前学习窗口的 50 条有效记录。

## 回放与逐路由启用

用同一段真实 Worker 日志回放发送时冻结的旧估算、新原始估算、新中心估算和保守估算。也可以传入轮转日志，支持 gzip。工具按 `attempt_id` 去重，按请求开始时间重放，仅使用该请求开始前已经完成的历史样本。离线重放值和当时从缓存取到的发送时预测分别报告。

```powershell
uv run --no-sync python scripts/replay_token_estimation.py logs/services/worker.log --output scratch/token-replay.json
uv run --no-sync python scripts/replay_token_estimation.py logs/services/worker.log --real-worker-logs --route <路由键> --output scratch/token-active.json
```

第二条命令用于确认来源为真实 Worker 的采样。建议用 `--route` 先选一个路由，路由键可在诊断报告的 `routes` 中找到。诊断命令生成的报告无法启用路由。

每个路由的报告包含实际用量配对率、缺失原因、中位绝对相对误差、P95 低估误差、上下文上限漏判及提前告警，以及估算和数据库写入 P95 耗时。对照同一请求的预估与实际输入可检查预算边界。报告也模拟相同请求在现有紧急压缩阈值下的新旧判定差异。压缩实际执行和摘要效果由中间件回归验证。压缩过或经后续处理改变的请求仅进入最终请求误差统计。

启用报告需满足以下条件。

- 每条样本的真实用量与请求尝试配对。存在同一尝试 ID 的冲突时，整个报告不批准启用。
- 已有一个完整的 50 条校准窗口，再使用至少 20 条独立样本比较新旧预测。其中至少 5 条与压缩前的输入相同、未压缩且实际输入达到可用上限的 80%。
- 中心估算的中位相对误差和低估 P95 均不劣于旧估算，至少一项改善。上限漏判和提前告警均无增加，报告里没有该路由的已知提供方溢出。

```dotenv
TOKEN_ESTIMATION_MODE=active
TOKEN_ESTIMATION_ACTIVE_REPORT=/opt/model-tokenizers/token-active.json
```

重启 Worker 读取配置。报告按网关、调用协议、规范模型 ID、分词器版本及请求计数规则绑定。未批准的路由、缓存缺失或过期、学习量不足、降级分词器以及无法覆盖的请求继续影子采集。Profile 就绪后，获准路由的单次压缩决策固定使用一个中心比例。普通与紧急阈值、工具批次、输出预留、摘要回收条件继续沿用现有策略。P95 估算用于回放和观测。

角色技能中间件在 Token 观测与压缩之前注入一次技能提示词。三种模式都将这部分系统提示词计入输入预算，可能比调整顺序前更早达到压缩阈值。对比压缩决策时，按部署版本或 Worker 切换时间分开回放。预览仍复用历史推理清理逻辑。备用模型按自身路由记录用量。日志只记录压缩前后的输入是否匹配，比较用的指纹留在内存。

要回退某个路由，从报告中移除该路由并重启 Worker。将模式切为 `shadow` 可对所有路由恢复旧压缩计数，同时继续采集。切为 `legacy` 可关闭新增采集。

本轮实际日志与固定夹具的对比、回归和审查结论见 [第四步验证与 Review](token-calibration-review.md)。
