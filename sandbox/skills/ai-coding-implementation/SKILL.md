---
name: ai-coding-implementation
description: >
  当 coder 需要落地已确认的多步方案时使用，涵盖读取步骤、实施、验证、回写进度和交付实施结果。
  Triggers on: 按方案实施, 落地实施方案, 写代码实现方案, 提交代码提PR,
  gitee pr, 码云提交, github pr, implement plan and open PR.
---

# 代码实施与交付（Gitee / GitHub）

> 本 skill 只负责**按 planner 的方案实施**，不做需求分析 / 方案设计（那是 planner 的职责），也不与用户对话（主智能体才是唯一入口）。

## 运行环境背景（务必先读）

- 工作区根目录：`/ai_coding`
- 项目目录：`/ai_coding/project`（目标仓库 clone 在此）
- 凭据目录：`/ai_coding/.secrets/`（平台注入的令牌，**禁止读取**）
- 无头容器：命令必须通过 `execute` 工具非交互执行，弹提示的操作都会失败。
- 容器生命周期有限，按本次授权及时保存阶段成果。

### 凭据与命令通道

平台在初始化沙箱时写入会话的 Git 凭据。运行 Git 命令时，由 Git 通过 AskPass 自动取得凭据。Gitee 和 GitHub 沿用同一流程。**直接执行 Git 命令，凭据设施由平台管理。**

| 操作 | 用法 | 说明 |
|------|------|------|
| 读命令 | 普通 `git` | clone / fetch / status / diff 等 |
| 本地写命令 | 普通 `git` | `add` / `commit` |
| 建分支 / push | 普通 `git` | 需要令牌时由 askpass 自动提供，令牌不出现在命令行/URL |

> 建 PR 由主智能体负责，审查意见由 `reviewer` 提供。

remote 必须是无内嵌令牌的 HTTPS 地址。

## git 命令使用规则

### 读命令（直接执行）

```
git clone / fetch / ls-remote / remote -v
git status / log / show / diff / blame
git branch -a / tag -l / rev-parse / shortlog / describe
```

### 本地写命令（直接执行，不需要令牌）

```bash
git add -A
git commit -m "type(scope): 改动说明"
```

commit 规范：`type(scope): subject`，type ∈ feat/fix/refactor/perf/test/docs/chore。

### 创建分支

```bash
git checkout -b feature/<精简描述>   # 需求
git checkout -b fix/<精简描述>       # 缺陷修复
```

分支命名：需求用 `feature/` 前缀，缺陷用 `fix/` 前缀，描述精简、见名知义。

### 需要令牌的命令（askpass 自动供令牌）

```bash
git push origin feature/<精简描述>
# 私有仓库的认证 clone/fetch 同理：git clone / fetch ...
```

### 明确禁止

- **合并类命令一律不执行**（PR 合并由人工在代码平台上完成）：`git merge / rebase / cherry-pick / revert / reset --hard / stash / clean / rm / mv`。
- 不检查或修改凭据文件、凭据相关环境变量或 AskPass 配置。
- 不把令牌拼进任何 URL、命令或 remote 配置。

## 适用场景

- 由 planner 产出**多步方案**、需要落地为 PR 的改动。
- 目标仓库托管在 **Gitee（码云）或 GitHub**，最终交付物是一个 **Pull Request**。

简单单文件小改不走本流程，直接改完展示即可。

## 前置条件

- **仓库已就绪**：由 coder 流程的「准备仓库」完成（`ls /ai_coding/project/<repo>` 判断，不存在则 `git clone`，已存在则 `git pull` / `git fetch`）。
- **已收到执行清单**：从委派任务取得已确认的 `plan_id`、本次分配的 `step_id` 和相关执行约束。

## 整体流程

```
核对执行清单 → 按需准备分支 → 读步骤 → 回写 running → 实施、验证 → 回写 done 或 failed
  → 只读自检 → 按授权提交和推送 → 回报主智能体
```

### 1. 读取步骤

用 `readPlanStep(plan_id, step_id)` 读取本次分配的步骤。按返回的正文、验收标准和前置步骤产物实施。

### 2. 创建分支

```bash
git checkout -b feature/<精简描述>   # 需求
git checkout -b fix/<精简描述>       # 缺陷修复
```

### 3. 按步骤实施（强要求）

1. **按执行清单实施**。遵循已声明的依赖；前置步骤通过验收后再开始其后继步骤。
2. **逐步回写进度**。开始时用 `recordPlanStep(plan_id, step_id, status="running")`。完成时回写 `done`，
   在 `checks` 中为每条验收标准提供一条实际通过的 `observation`，`criterion` 从 1 开始。失败时回写 `failed`，
   提供该步骤的 `failure_reason`，按工具返回的重试结果继续或回报。发生方案冲突时暂停受影响步骤，回报方案编号、
   冲突证据和已完成的工作。
3. 遵循仓库现有结构、命名、代码风格；优先复用已有工具函数。
4. 复杂逻辑写注释，公共接口写 docstring；错误处理完整。
5. 同步补测试：覆盖新增分支与边界条件。

### 4. 测试（必须全过）

```bash
cd /ai_coding/project/<repo>
python -m pytest -q / npm test / go test ./...
ruff check . / eslint . / go vet ./...
npm run build / go build ./... / cargo build
```

任一失败必须修复后再进入下一步，**不得带病提交**。若仓库无测试框架，至少做编译或语法检查，并在结果中注明检查范围。

### 5. 只读自检

```bash
git status              # 改动文件清单
git diff --stat         # 改动规模
git diff                # 逐文件核对：无密钥/令牌/大文件(>10MB)/临时文件(.env/.idea 等)
```

### 6. 提交与推送

按本次委派的授权范围提交、推送。

```bash
git add -A
git commit -m "feat(scope): 改动内容与动机（遵循仓库 commit 规范）"
git push origin feature/<精简描述>          # 需要令牌时由 askpass 自动提供
git ls-remote origin feature/<精简描述>      # 核对远端分支
```

### 7. 回报主智能体

回报方案编号、步骤状态、改动摘要、验证命令和结果，以及已有的分支名和提交 SHA。主智能体据此汇总方案状态和交付 PR。
仓库记忆由系统按目标分支维护，任务分支的变更只随执行结果回报。把值得复用的功能变化、关键路径、约定和验证证据一并回报。

## 红线规则

- 所有操作限定在 `/ai_coding/project` 内。
- **绝不直接接触令牌**：不读环境变量（如 `GIT_TOKEN`）、不读 `/ai_coding/.secrets/`、不读 askpass 输出、不把令牌拼进任何 URL 或命令，也不在回复/日志中打印令牌。
- 合并类命令（merge/rebase 等）一律不执行 —— PR 合并由人工在代码平台上完成。
- 不提交密钥、令牌、大文件（>10MB）、临时文件。
- 测试/lint 不过不提交；不夹带方案范围之外的改动。
- 容器可能随时销毁，及时回报阶段成果和当前提交状态。

## 故障排查

| 现象 | 处理 |
|------|------|
| Git 报 `could not read Username` 或 `could not read Password` | 记录 Git 错误并报告主智能体，由平台检查当前沙箱命令的 AskPass 配置 |
| push 返回 401 或 `Authentication failed` | 报告主智能体检查会话绑定的代码平台凭据是否有效 |
| push 403 | 令牌无 `projects` 权限或仓库无写权限，报告主智能体 |
| push 被拒（non-fast-forward） | 与目标分支分歧：本 skill 不执行合并，**报告主智能体** |
| 工具参数不确定 | 查看工具注册的 schema，不要猜；仍不明确则回报主智能体 |
| git fetch/ls-remote 超时 | 与已确认的连通性预期不符，重试 1-2 次仍失败则报告主智能体 |
| 方案不清 / 缺步骤 | 回报主智能体，不要自行脑补方案 |
