<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef, watch } from 'vue'
import {
  cancelChat,
  consumeStream,
  createSession,
  bindSessionRepository,
  getSessionRepositories,
  listRegisteredRepositories,
  type RegisteredRepository,
  type RepositoryBindingInput,
  type SessionRepository,
  submitArchive,
  getArchivePreflight,
  type ArchivePreflight,
  branchSession,
  archiveDownloadUrl,
  destroySession,
  ensureWorkspace,
  getRecords,
  getAssistantSnapshot,
  getClarification,
  getPendingInterrupt,
  resumeInterrupt,
  type InterruptResponse,
  InterruptExpiredError,
  type CredentialMode,
  getSession,
  getAuthConfig,
  getAuthMe,
  getMyProfile,
  logout,
  renameSession,
  setUnauthorizedHandler,
  listSessions,
  postChat,
  subscribeExecution,
  type ChatEvent,
  type ClarificationAnswer,
  type ClarificationInfo,
  type InterruptInfo,
  type PlanInfo,
  type ReviewInfo,
  type PlanStep,
  type RecordItem,
  type SessionItem,
  type TodoItem,
  type UsageContext,
  type UsageDetail,
  type ChangesInfo,
  type WorkspaceStatus,
  type AuthUser,
  type MyProfile,
} from './lib/api'
import { renderMarkdown } from './lib/markdown'
import MarkdownContent from './components/MarkdownContent.vue'
import MemoryPanel from './components/panels/MemoryPanel.vue'
import PrPanel from './components/panels/PrPanel.vue'
import SessionEnvironmentPanel from './components/SessionEnvironmentPanel.vue'
import UsagePanel from './components/panels/UsagePanel.vue'
import RepositoryPicker from './components/RepositoryPicker.vue'
import RepoPanel from './components/panels/RepoPanel.vue'
import ChangesPanel from './components/panels/ChangesPanel.vue'
import ReviewCard from './components/ReviewCard.vue'
import SettingsPage from './components/settings/SettingsPage.vue'
import ClarificationDialog from './components/ClarificationDialog.vue'
import CredentialRequestDialog from './components/CredentialRequestDialog.vue'
import GitApprovalDialog from './components/GitApprovalDialog.vue'
import HandoffRun from './components/HandoffRun.vue'
import ResourcePanel from './components/panels/ResourcePanel.vue'
import ReasoningBlock from './components/ReasoningBlock.vue'
import LoginPage from './components/LoginPage.vue'
import PasswordChangeGate from './components/PasswordChangeGate.vue'
import { usePanelWidth } from './lib/splitter'
import { splitLongText } from './lib/streamblocks'
import { CREDENTIAL_INPUT_NOTICE, clarificationAnswerLabels, clarificationSteps } from './lib/clarification'
import { applyRunTrace, createRunTree, handoffNarration, type RunTree } from './lib/runs'
import { shouldShowTodos } from './lib/todos'
import { readView, watchView, writeView, type AppView, type SettingsPanel } from './lib/viewState'
import { draftFor, withDraft, type SessionDrafts } from './lib/sessionDrafts'
import { selectedRepositoryId, repositoryResource, sessionResourceLink, resourceKey, resourceTitle, type ResourceLink } from './lib/resourceLinks'
import { formatMessageTime } from './lib/messageTime'
import { assistantForRun, ensureAssistant, prependHistory, replayParts } from './lib/runMessages'

type ReasoningPart = { kind: 'reasoning'; id: number; agent: string; content: string }
type ProgressPart = { kind: 'progress_text'; content: string; source: string }

/** AI 消息里的结构化块；用户消息恒为单个 text 块。待办树固定渲染在回复最下边。 */
type Part =
  /** `sealed` = 这块已经写完，不会再变（流式分块用，见 streamblocks.ts）。 */
  | { kind: 'text'; content: string; sealed?: boolean }
  /** 思考：只在前端存在、不落库；与正文同处 `parts`，按到达顺序交错。 */
  | ReasoningPart
  | ProgressPart
  | { kind: 'todos'; items: TodoItem[] }
  /**
   * 方案：以**一条链接**出现在聊天流里，点开就地展开。
   *
   * 原来方案只活在右侧「计划」面板里 —— 面板取消之后，方案改由聊天流承载：实时那帧来自
   * SSE 的 `plan` 事件，刷新后那条来自落库的 `type='plan'` 记录，两边形状一样。
   */
  | { kind: 'plan'; plan: PlanInfo }
  | { kind: 'review'; review: ReviewInfo }
  | { kind: 'handoff'; tree: RunTree }

interface Message {
  role: 'user' | 'assistant'
  parts: Part[]
  /** 历史记录 id；实时消息没有（翻页游标只认历史记录）。 */
  recordId?: number
  /** 该条消息的时间，ISO 串（历史来自记录，实时取本地钟）；流没结束时是空串。 */
  at: string
  /** 同一轮的暂停、恢复和最终快照共用这个 ID。 */
  runId?: string
  /**
   * 这一轮的 token 账（只有 AI 消息有）。历史来自记录里的 `usage` 字段，实时来自 SSE 的
   * `usage` 帧 —— **两者同一份形状**，所以一条渲染路径。
   *
   * 注意它是**这一段对话**的消耗，不是「这一条离窗口上限有多近」：子智能体用的是别的模型
   * （coder 是 1M 窗口），它们的量也算在这一条上。要看压力看输入框上方那条。
   */
  usage?: UsageDetail | null
  /**
   * 这一轮改了什么（**建成 PR 才有**）。历史来自记录里的 `changes`，实时来自 SSE 的
   * `changes` 帧 —— 同一份形状，一条渲染路径。数据是服务端在**本地代码缓存**里算的，
   * 所以沙箱被回收之后点开某个文件照样看得到 diff。
   */
  changes?: ChangesInfo | null
  /**
   * 这一轮从什么时候开始跑的（epoch 毫秒）—— 用来在回复最上面显示 `working… 12s`。
   *
   * 两个来源：**自己发的**那轮就是发送时刻；**刷新/重新打开时正跑着的那轮**取
   * **用户那条消息的时间**（用户口径：「未打开场景下突然打开，从现在开始计时 + 从用户发的
   * 消息算」）—— 于是数字是「这一轮已经跑了多久」，即使我们才刚开始看。
   */
  startedAt?: number
  /** 跑完之后冻结下来的总时长（毫秒）；没跑完就是 undefined */
  elapsedMs?: number
}

function formatUsageCounts(input: number, output: number, models: number, tools?: number): string {
  const k = (n: number) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n))
  const summary = `输入 ${k(input)} · 输出 ${k(output)} · 模型 ${models} 次`
  return tools === undefined ? summary : `${summary} · 工具 ${tools} 次`
}

function usageSummary(u: UsageDetail): string {
  const calls = u.calls_by_role ?? {}
  const agentModels = Object.values(calls).reduce((sum, [models]) => sum + models, 0)
  const otherModels = Object.entries(u.by_actor ?? {}).reduce(
    (sum, [actor, tokens]) => sum + (calls[actor] ? 0 : (tokens.calls ?? 0)), 0,
  )
  return formatUsageCounts(u.totals.input, u.totals.output, agentModels + otherModels, u.tool_calls)
}

/** 角色名（账里的归类名 → 中文），与 Token 面板同一张表。 */
const USAGE_ACTOR_LABEL: Record<string, string> = {
  main: '主控',
  planner: 'planner',
  coder: 'coder',
  reviewer: 'reviewer',
  internal: '摘要',
  intent: '意图分类',
}

function usageActorLabel(key: string): string {
  return USAGE_ACTOR_LABEL[key] ?? key
}

/** 展开的角标（消息下标 → 是否展开明细）。与待办折叠、方案步骤同一套做法。 */
const usageOpen = ref<Record<number, boolean>>({})

function toggleUsage(index: number) {
  usageOpen.value[index] = !usageOpen.value[index]
}

/**
 * 右栏里的「本轮改动」内嵌页：`null` ＝ 没开；有值 ＝ 盖在当前标签页上。
 * 再点同一个角标会关掉它（返回原来的标签）。
 */
const changesPage = ref<ChangesInfo | null>(null)
const resourceTabs = ref<{ key: string; link: ResourceLink; title: string }[]>([])
const activeResource = ref<string | null>(null)

function selectResource(key: string) {
  activeResource.value = key
  changesPage.value = null
  panelCollapsed.value = false
}

function openResource(link: ResourceLink) {
  if (repositoryResource(link) && link.repositoryId === undefined) {
    link = { ...link, repositoryId: selectedRepoId.value }
  }
  const key = resourceKey(link)
  const existing = resourceTabs.value.find((tab) => tab.key === key)
  if (existing) existing.link = link
  else resourceTabs.value.push({ key, link, title: resourceTitle(link) })
  selectResource(key)
}

function closeResource(key: string) {
  const index = resourceTabs.value.findIndex((tab) => tab.key === key)
  if (index < 0) return
  resourceTabs.value.splice(index, 1)
  if (activeResource.value === key) {
    activeResource.value = resourceTabs.value[index]?.key ?? resourceTabs.value[index - 1]?.key ?? null
    changesPage.value = null
  }
}


function openChanges(info: ChangesInfo) {
  if (changesPage.value === info && !panelCollapsed.value) {
    changesPage.value = null
    return
  }
  changesPage.value = info
  panelCollapsed.value = false
}

const REASONING_AGENT_LABEL: Record<string, string> = {
  main: '主控',
  planner: 'planner',
  coder: 'coder',
  reviewer: 'reviewer',
}

function reasoningAgentLabel(agent: string): string {
  return REASONING_AGENT_LABEL[agent] ?? (agent || '子智能体')
}

let reasoningSequence = 0

function usageRows(u: UsageDetail): { actor: string; label: string; summary: string }[] {
  const usage = u.by_actor ?? {}
  const calls = u.calls_by_role ?? {}
  const actors = [...new Set([...Object.keys(usage), ...Object.keys(calls)])]
  actors.sort((a, b) => Number(b === 'main') - Number(a === 'main') || a.localeCompare(b))
  return actors.map((actor) => {
    const tokens = usage[actor]
    const models = calls[actor]?.[0] ?? tokens?.calls ?? 0
    const tools = u.tool_calls === undefined ? undefined : (calls[actor]?.[1] ?? 0)
    return {
      actor,
      label: usageActorLabel(actor),
      summary: formatUsageCounts(tokens?.input ?? 0, tokens?.output ?? 0, models, tools),
    }
  })
}

/**
 * 「这一轮改了什么」：摘要那一行的文案 + 文件列表的展开状态。
 *
 * 折叠状态与「看过的 diff」都按**消息下标**记（与 token 明细同一个口径：窗口往前滑时
 * 下标不能跟着变，所以用绝对下标）。
 */
function changesSummary(info: ChangesInfo): string {
  const files = info.total ?? info.files.length
  const added = info.files.reduce((sum, f) => sum + f.added, 0)
  const deleted = info.files.reduce((sum, f) => sum + f.deleted, 0)
  return `改动 ${files} 个文件 · +${added} −${deleted}`
}


/**
 * 这一轮跑了多久：`working… 12s` 的依据。
 *
 * - 跑着的消息且我们知道起点 → 用**现在**减起点，所以数字会自己走；
 * - 跑完的消息 → 用冻结下来的 `elapsedMs`（刷新回放时也照实显示）；
 * - 没有起点（老的记录）→ 不显示。
 *
 * 「不需要很精确」（用户口径）：秒级、不补零、超过一分钟给 `1m03s`。
 */
/** 每秒走一下的「现在」——只在有活在跑的时候才开定时器（见下面的 watch）。 */
const nowTick = ref(Date.now())

function elapsedLabel(m: Message): string {
  const total = m.elapsedMs ?? (m.startedAt ? nowTick.value - m.startedAt : 0)
  if (!Number.isFinite(total) || total < 0) return ''
  const seconds = Math.round(total / 1000)
  if (seconds < 60) return `${seconds}s`
  return `${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, '0')}s`
}

/**
 * 上下文压力（输入框上方那条）。
 *
 * 取**最近一次拿到的账**：本轮刚开始还没账时留上一轮的，刷新页面后由记录回填 ——
 * 否则那条提示会一闪一闪。
 */
const latestContext = computed<UsageContext | null>(() => {
  for (let i = messages.value.length - 1; i >= 0; i--) {
    const ctx = messages.value[i].usage?.context
    if (ctx && ctx.window > 0) return ctx
  }
  return null
})

/**
 * 压力档位：低于告警线＝中性，过了告警线＝警告色，过了危险线＝危险色。
 *
 * 两条线**由服务端随上下文那一格发下来**（服务启动时配置），
 * 界面不写死 —— 阈值只有一个出处。旧记录没这两格时按 0.6 / 0.8 兜（与服务端默认值一致）。
 */
const contextLevel = computed(() => {
  const ctx = latestContext.value
  if (!ctx) return 'none'
  const alert = ctx.alert_ratio ?? 0.8
  const warn = ctx.warn_ratio ?? 0.6
  if (alert > 0 && ctx.ratio >= alert) return 'alert'
  if (warn > 0 && ctx.ratio >= warn) return 'warn'
  return 'none'
})

const contextPercent = computed(() => {
  const ctx = latestContext.value
  if (!ctx || ctx.window <= 0) return 0
  return Math.min(100, Math.round(ctx.ratio * 100))
})

const latestDelegateContext = computed(() => {
  for (let i = messages.value.length - 1; i >= 0; i--) {
    const message = messages.value[i]
    if (message.role === 'user') break
    if (message.usage?.context) return message.usage.context.delegate
  }
  return undefined
})

function formatContextTokens(tokens: number, window: number): string {
  return `${tokens.toLocaleString('en-US')} / ${window.toLocaleString('en-US')} Token`
}

/**
 * 往末尾追加正文。
 *
 * 只续写在**还没封口**的那一块上：封口块的内容从此不再变，模板里的 `v-memo="[p.content]"`
 * 就会跳过它，流式那一帧只重渲染最后这一小块（切点规则见 streamblocks.ts）。
 */
function pushText(parts: Part[], text: string) {
  if (!text) return
  const last = parts[parts.length - 1]
  if (last?.kind === 'text' && !last.sealed) last.content += text
  else parts.push({ kind: 'text', content: text })
}

/**
 * 待办树：整棵只有一份，每帧整体替换。
 *
 * 模型每次 `write_todos` 给的都是全量清单，追加式的块序列只会留下一串过时快照。
 * 后端也是这么攒的（树排在正文之后），所以这里没有块号、也不需要块号。
 */
function pushTodos(parts: Part[], items: TodoItem[]) {
  const index = parts.findIndex((part) => part.kind === 'todos')
  if (index >= 0) {
    // 替换整个 part，避免只改嵌套数组后订阅回调停留在旧渲染结果。
    parts[index] = { kind: 'todos', items }
    return
  }
  parts.push({ kind: 'todos', items })
}

/** 取这条消息里的方案块（没有就是 null）。一条消息最多一块 —— 见 `pushPlan`。 */
function planPart(m: Message): PlanInfo | null {
  for (const p of m.parts) if (p.kind === 'plan') return p.plan
  return null
}

/**
 * 方案块：**同一份方案只占一块**。
 *
 * 方案在实施过程中会被反复改（`recordPlanStep` 更新步骤进度后推送快照），追加式渲染会变成
 * 一屏「方案已更新」；所以按「这条消息里已有的那块」就地替换。传 `null` 表示方案被删了，
 * 把块摘掉。
 */
function pushPlan(parts: Part[], info: PlanInfo | null) {
  const at = parts.findIndex((p) => p.kind === 'plan')
  if (!info) {
    if (at >= 0) parts.splice(at, 1)
    return
  }
  if (at >= 0) (parts[at] as { kind: 'plan'; plan: PlanInfo }).plan = info
  else parts.push({ kind: 'plan', plan: info })
}

function pushReview(parts: Part[], review: ReviewInfo) {
  const index = parts.findIndex(
    (part) => part.kind === 'review' && part.review.review_id === review.review_id,
  )
  if (index >= 0) parts[index] = { kind: 'review', review }
  else parts.push({ kind: 'review', review })
}

function pushRun(parts: Part[], trace: import('./lib/api').RunTrace) {
  let part = parts.find(
    (p): p is Extract<Part, { kind: 'handoff' }> =>
      p.kind === 'handoff' && p.tree.root_id === (trace.root_run_id || trace.run_id),
  )
  if (!part) {
    if (trace.node_kind !== 'handoff' || trace.phase !== 'start') return
    part = { kind: 'handoff', tree: createRunTree(trace) }
    parts.push(part)
    return
  }
  // 从第 0 帧重放时按根节点重建对应子树，其余已完成的子树保持原样。
  if (trace.node_kind === 'handoff' && trace.phase === 'start' && trace.run_id === part.tree.root_id) {
    part.tree = createRunTree(trace)
    return
  }
  applyRunTrace(part.tree, trace)
}

function handoffParts(m: Message): RunTree[] {
  return m.parts
    .filter((p): p is Extract<Part, { kind: 'handoff' }> => p.kind === 'handoff')
    .map((p) => p.tree)
}

/** 落库那条方案记录 → 方案块。字段来自后端 `plan_payload`（extra 里带 plan_id/status/steps）。 */
function planFromRecord(r: {
  content: string | null
  summary: string | null
  extra: any
}): PlanInfo | null {
  const extra = r.extra ?? {}
  const planId = Number(extra.plan_id ?? 0)
  if (!planId) return null
  return {
    plan_id: planId,
    title: r.summary ?? null,
    status: String(extra.status ?? 'pending'),
    steps: Array.isArray(extra.steps) ? extra.steps : [],
    content: r.content ?? null,
    updated_at: '',
  }
}

// 方案链接的展开态（按 plan_id 记）。默认收起：它常常只是「这轮做了什么」的索引，
// 正文和步骤都点开才看，免得一屏被方案全文占满。
const planOpen = ref<Record<number, boolean>>({})

function isPlanOpen(id: number): boolean {
  return Boolean(planOpen.value[id])
}

function togglePlan(id: number) {
  planOpen.value = { ...planOpen.value, [id]: !planOpen.value[id] }
}

/* 模板里用的取值助手：都返回安全值，省得在模板里写非空断言。 */
function planTitle(m: Message): string {
  return planPart(m)?.title || '实施计划'
}

function planStatus(m: Message): string {
  return planPart(m)?.status || 'pending'
}

function planSteps(m: Message): PlanStep[] {
  return planPart(m)?.steps ?? []
}

function planMarkdown(m: Message): string {
  return planPart(m)?.content ?? ''
}

function planProgress(m: Message): string {
  const info = planPart(m)
  if (!info || !info.steps.length) return ''
  return `已完成 ${planDone(info)}/${info.steps.length}`
}

function reviewParts(m: Message): ReviewInfo[] {
  return m.parts.filter((part): part is Extract<Part, { kind: 'review' }> =>
    part.kind === 'review',
  ).map((part) => part.review)
}

function requestCreatePr(review: ReviewInfo): void {
  if (loading.value || !workspaceReady.value || !currentId.value) return
  input.value =
    `请基于当前代码任务创建 PR（最近一次 review_id=${review.review_id}）；` +
    '随后对最终 PR Diff 做正式审查，并明确提醒我合并以完成本阶段任务。'
  void send()
}

/** 取一条消息的待办树（没有就是空数组）。 */
function todosPart(m: Message): TodoItem[] {
  for (const p of m.parts) if (p.kind === 'todos') return p.items
  return []
}

/**
 * 这条消息的待办树要不要画出来。
 *
 * 整棵树全完成、且这一轮已经收尾（`at` 落上了）就不画 —— 跑完留在气泡下面的那份
 * 全绿清单只是噪音。判定规则见 todos.ts。
 */
function showsTodos(m: Message): boolean {
  return shouldShowTodos(todosPart(m), Boolean(m.at))
}

/** 正文块（`Part` 里 text 那一支）。 */
type TextPart = Extract<Part, { kind: 'text' }>

/**
 * 正文、进度与思考在同一条流里。待办、方案等独立组件不切断相邻正文，
 * 临时块移除后，同一份正式回复也可以连续渲染为 Markdown。
 *
 * 为什么要分组：流式分块（见 streamblocks.ts）会把一段长回复切成多块，块与块之间只是
 * 「这一帧哪些内容要重渲染」的界限，视觉上必须还是一条连续正文 —— 每块各占一个气泡的话，
 * 每 1.5 KB 就会断一次、还多出 16px 间距。待办 / 方案不参与这条流，仍固定在底部渲染。
 */
type FlowEntry =
  | { kind: 'text'; parts: TextPart[] }
  | ReasoningPart
  | ProgressPart

function isFlowPart(part: Part): part is TextPart | ReasoningPart | ProgressPart {
  return part.kind === 'text' || part.kind === 'reasoning' || part.kind === 'progress_text'
}

function flowEntries(m: Message): FlowEntry[] {
  const out: FlowEntry[] = []
  let current: TextPart[] | null = null
  for (const p of m.at ? m.parts : replayParts(m.parts)) {
    if (!isFlowPart(p)) continue
    if (p.kind !== 'text') {
      current = null
      out.push(p)
      continue
    }
    if (!current) {
      current = []
      out.push({ kind: 'text', parts: current })
    }
    current.push(p)
  }
  return out
}

/**
 * 一组连续正文拼成一份完整的 Markdown。
 *
 * 流式期间这些块是为了「只重渲染最后一块」而切开的；任务结束时要把它们拼回去，
 * 一次 `renderMarkdown` 渲染整组 —— 否则列表 / 表格会在块边界处断掉。
 */
function groupText(group: TextPart[]): string {
  return group.map((p) => p.content ?? '').join('')
}

/** 历史里的待办归一化：新记录是 `{content, status, children?}`，老记录只有字符串。 */
function todoItems(raw: any): TodoItem[] {
  return (raw ?? []).map((t: any): TodoItem => {
    if (typeof t === 'string') return { content: t, status: 'pending' }
    const item: TodoItem = {
      content: String(t?.content ?? ''),
      status: String(t?.status ?? 'pending'),
    }
    const children = todoItems(t?.children)
    if (children.length) item.children = children
    return item
  })
}

/**
 * 子任务折叠态：key 认的是「哪条消息里的哪一项」，不是条目文本。
 *
 * 按文本记会把文本相同的项串成同一个开关：一轮里可能落下两个同名的兜底容器
 * （子智能体名取不到时都叫「子智能体任务」，见 `stream.py` 的 `_container`），
 * 不同消息里也会出现一模一样的条目 —— 点一个，它们全跟着开合。
 *
 * 点过的记在这里、一直算数；没点过的走默认规则 —— 父项或任一子项还在跑就展开
 * （子智能体的进度正是这时候要看的），跑完自己收起。
 */
const todoOpen = ref<Record<string, boolean>>({})

/** 树内一项的折叠 key：消息下标 + 文本 + 「同文本第几次出现」。 */
function todoKey(m: Message, k: number, msgIndex: number): string {
  const items = todosPart(m)
  const item = items[k]
  let nth = 0
  for (let i = 0; i < k; i++) if (items[i]?.content === item?.content) nth++
  return `${msgIndex}:${item?.content ?? ''}#${nth}`
}

function isTodoOpen(m: Message, k: number, msgIndex: number): boolean {
  const chosen = todoOpen.value[todoKey(m, k, msgIndex)]
  if (chosen !== undefined) return chosen
  const t = todosPart(m)[k]
  return t.status === 'in_progress' || (t.children ?? []).some((c) => c.status === 'in_progress')
}

function toggleTodo(m: Message, k: number, msgIndex: number) {
  const key = todoKey(m, k, msgIndex)
  todoOpen.value = { ...todoOpen.value, [key]: !isTodoOpen(m, k, msgIndex) }
}

/** 折叠按钮上的进度：已完成子任务数 / 子任务总数。 */
function doneCount(t: TodoItem): string {
  const kids = t.children ?? []
  return `${kids.filter((c) => c.status === 'completed').length}/${kids.length}`
}

/** 用户消息恒为单个正文块，取它的纯文本。 */
function userText(m: Message): string {
  const first = m.parts[0]
  return first?.kind === 'text' ? first.content : ''
}

/** 状态位只认三种样式；认不出来的一律按 pending 画（老数据、后端的意外取值）。 */
function statusClass(status: string): string {
  return status === 'completed' || status === 'in_progress' ? status : 'pending'
}

/** 历史记录 → 块序列：有落库的 parts 就按它回放，没有（纯正文回合）退回 content。 */
function partsOf(r: { content: string | null; summary: string | null; extra: any }): Part[] {
  // 澄清轮的最终产物是结构化弹窗 + 一句问题。旧记录曾把原始 <CLARIFY> 和
  // 伪待办塞进 parts；这里以 content 为准，不能让历史脏数据重新覆盖正文。
  if (r.extra?.clarification) {
    return [{ kind: 'text', content: r.content || r.extra.clarification.question || '' }]
  }
  const saved = r.extra?.parts
  if (Array.isArray(saved) && saved.length) {
    return saved.flatMap((p: any): Part[] => {
      if (p?.kind === 'progress_text' || p?.kind === 'reasoning') return []
      if (p?.kind === 'todos') return [{ kind: 'todos', items: todoItems(p.items) }]
      if (p?.kind === 'handoff' && Array.isArray(p.events) && p.events.length) {
        const tree = createRunTree(p.events[0])
        for (const event of p.events.slice(1)) {
          if (handoffNarration(event)) continue
          applyRunTrace(tree, event)
        }
        return [{ kind: 'handoff', tree }]
      }
      return [{ kind: 'text', content: String(p?.content ?? '') }]
    })
  }
  return [{ kind: 'text', content: r.content || r.summary || '' }]
}

const sessions = ref<SessionItem[]>([])
const archivedSessionId = ref('')
const viewingArchive = computed(() => Boolean(currentId.value && currentId.value === archivedSessionId.value))
const readOnlySessionId = ref('')
const viewingOtherUser = computed(() => Boolean(currentId.value && currentId.value === readOnlySessionId.value))
const readOnlyChat = computed(() => viewingArchive.value || viewingOtherUser.value)
const showAllSessions = ref(false)
const archivingId = ref('')
const sessionRename = ref<{ sessionId: string; title: string; error: string; saving: boolean } | null>(null)
const sessionTitleInputs = ref<HTMLInputElement[]>([])
const currentId = ref<string>('')
const messages = ref<Message[]>([])
/**
 * 输入草稿按会话隔离。
 *
 * 这里不能用一个全局字符串：切换会话时它会把 A 会话写到一半的内容带到 B。草稿只活在
 * 当前页面内存里，不写 localStorage，避免共享浏览器或多标签页时把内容串到别的账号/会话。
 */
const composerDrafts = ref<SessionDrafts>({})

function setComposerDraft(sessionId: string, value: string) {
  composerDrafts.value = withDraft(composerDrafts.value, sessionId, value)
}

function clearComposerDraft(sessionId: string) {
  setComposerDraft(sessionId, '')
}

/**
 * 首屏只渲染最近这么多条，更早的点「显示更早」再往前放。
 *
 * 一条回复动辄几 KB，180 条的会话就是 270 KB 级的 DOM；它同时抬着两笔成本 —— 打开会话时
 * 一次性渲染（实测 120ms 阻塞）和流式每帧的强制重排版（实测 8~9ms，随消息数上涨）。
 * 历史本来就一次拉回内存了，这里只是先不挂进 DOM。
 */
// 历史已经由后端按 20 条分页；这里不再做本地截断（保留变量是为了模板 key 的兼容）。
const VISIBLE_TAIL = Number.MAX_SAFE_INTEGER
const visibleTail = ref(VISIBLE_TAIL)
/** 被挡在前面的条数；0 表示这个会话全都在 DOM 里。 */
const hiddenCount = computed(() => Math.max(0, messages.value.length - visibleTail.value))
const visibleMessages = computed(() =>
  hiddenCount.value ? messages.value.slice(-visibleTail.value) : messages.value,
)
function showEarlier() {
  void loadOlder()
}

function onMessagesScroll() {
  const box = msgBox.value
  if (!box) return
  // 用户翻上去之后浮出「回到最新」；回到底部（含程序化置底）它自己消失。
  atBottom.value = box.scrollHeight - box.scrollTop - box.clientHeight <= JUMP_LATEST_PX
  if (box.scrollTop <= 80) void loadOlder()
}

async function loadOlder() {
  const id = currentId.value
  if (!id || loadingOlder.value || !hasMoreHistory.value || !nextBeforeId.value) return
  const before = nextBeforeId.value
  const box = msgBox.value
  const previousHeight = box?.scrollHeight ?? 0
  const previousTop = box?.scrollTop ?? 0
  loadingOlder.value = true
  try {
    const page = await getRecords(id, before, 20, viewingArchive.value)
    if (currentId.value !== id) return
    const older = page.items
      .map(recordToMessage)
      .filter((m): m is Message => m !== null && m.parts.length > 0)
    if (older.length) {
      for (const message of older) {
        const plan = planPart(message)
        if (!plan) continue
        const duplicate = messages.value.find((m) => planPart(m)?.plan_id === plan.plan_id)
        if (!duplicate) continue
        const livePlan = planPart(duplicate)
        if (livePlan?.updated_at) pushPlan(message.parts, livePlan)
        pushPlan(duplicate.parts, null)
      }
      messages.value = prependHistory(older, messages.value)
      fillElapsedFromUser(messages.value)
    }
    hasMoreHistory.value = page.has_more
    nextBeforeId.value = page.next_before_id
    visibleTail.value = VISIBLE_TAIL
    await nextTick()
    if (box) box.scrollTop = box.scrollHeight - previousHeight + previousTop
  } catch (e: any) {
    setNotice(`更早的历史加载失败：${e?.message ?? e}`)
  } finally {
    loadingOlder.value = false
  }
}
const input = computed({
  get: () => {
    const id = currentId.value
    return draftFor(composerDrafts.value, id)
  },
  set: (value: string) => setComposerDraft(currentId.value, value),
})
/** 输入框高度随内容长（1→6 行）；超过 6 行框内滚动。 */
const composerInput = ref<HTMLTextAreaElement | null>(null)
const composerComposing = ref(false)
const COMPOSER_MAX_LINES = 6

/** Clear the active session draft and the textarea DOM in the same turn. */
function clearComposer(sessionId: string) {
  clearComposerDraft(sessionId)
  if (currentId.value === sessionId && composerInput.value) {
    composerInput.value.value = ''
  }
}

/**
 * Enter sends; IME confirm Enter stays inside the textarea.
 *
 * `isComposing` and the explicit composition flag cover both Chromium's
 * pre-`compositionend` keydown and browsers that keep the flag stale.
 */
function onComposerEnter(event: KeyboardEvent) {
  if (event.isComposing || composerComposing.value) return
  event.preventDefault()
  void send()
}

function fitComposer() {
  const el = composerInput.value
  if (!el) return
  // 输入框变高会把消息区压矮：原本贴着底的要重新贴回去，否则最后一行被顶出视口、
  // 「回到最新」也会误弹出来。
  const stick = atBottom.value
  const style = getComputedStyle(el)
  const line = parseFloat(style.lineHeight) || 22
  const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom)
  // border-box 下 offsetHeight - clientHeight 就是上下边框；不加回去会矮 2px，一直挂着滚动条。
  const border = el.offsetHeight - el.clientHeight
  const max = line * COMPOSER_MAX_LINES + padding
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight + border, max)}px`
  el.style.overflowY = el.scrollHeight + border > max ? 'auto' : 'hidden'
  if (stick) scrollToBottom()
}
// 发送清空 / 粘贴 / 快捷动作改值都会经过这里，不必在每个调用点各写一次。
watch(input, () => void nextTick(fitComposer))
const loading = ref(false)
const createError = ref('')
const hasMoreHistory = ref(false)
const loadingOlder = ref(false)
const nextBeforeId = ref<number | null>(null)
/** 当前要展示的澄清弹窗；null = 没有（或用户已经关掉）。 */
const clarification = ref<ClarificationInfo | null>(null)
const clarificationBusy = ref(false)
const pendingInterrupt = ref<InterruptInfo | null>(null)
const pendingInterruptBusy = ref(false)
const pendingInterruptOpen = ref(false)
const expiredInterrupt = ref<string | null>(null)

watch([currentId, pendingInterrupt, expiredInterrupt], ([id, approval, expiredId], _, onCleanup) => {
  if (!id || !approval) return
  const deadline = Date.parse(approval.expires_at)
  const interruptId = approval.interrupt_id
  const remaining = deadline - Date.now()
  if (!Number.isFinite(remaining)) return
  let stopped = false
  let timer: ReturnType<typeof setTimeout>
  onCleanup(() => {
    stopped = true
    clearTimeout(timer)
  })

  async function sync() {
    const delay = deadline - Date.now()
    if (expiredId !== interruptId && delay > 0) {
      timer = setTimeout(sync, Math.min(delay, 2147483647))
      return
    }
    // Do not interrupt a concurrent submit. Its response may already carry the execution ID.
    if (!pendingInterruptBusy.value) {
      pendingInterruptOpen.value = false
      if (expiredId !== interruptId) {
        expiredInterrupt.value = interruptId
        return
      }
      try {
        const pending = await getPendingInterrupt(id)
        if (stopped || currentId.value !== id || pendingInterrupt.value !== approval) return
        if (!pending) {
          await openSession(id)
          return
        }
        if (pending.interrupt_id !== interruptId) {
          pendingInterrupt.value = pending
          pendingInterruptOpen.value = true
          return
        }
        if (pending.resume_execution_id) {
          pendingInterrupt.value = null
          abortCurrentStream()
          await attachRunning(id, pending.resume_execution_id, pending.run_id)
          return
        }
      } catch {
        if (stopped) return
      }
    }
    if (!stopped) timer = setTimeout(sync, 2000)
  }

  timer = setTimeout(sync, expiredId === interruptId ? 0 : Math.max(0, Math.min(remaining, 2147483647)))
})

// 输入框上方那条快捷动作：默认收起（见模板处的说明）
const quickOpen = ref(false)
// 这一轮流是「用户自己喊停」的吗：本地据此补终止标记，并抑制 abort 带出来的那行「错误」
const stopping = ref(false)
// 当前流的本地中断句柄：点终止时 abort 它，本地立刻松手，不等后端收尾
let streamAbort: AbortController | null = null
let streamSessionId = ''
let streamGeneration = 0

/**
 * 主动放弃当前订阅。
 *
 * 浏览器对同一 HTTP/1.1 源只有约 6 条连接；重复 attach 同一轮会占满长连接，
 * 右侧面板的普通接口就只能在浏览器里 pending。切会话、回首页和卸载时必须先断。
 */
function abortCurrentStream(): void {
  const controller = streamAbort
  streamAbort = null
  streamSessionId = ''
  streamGeneration += 1
  controller?.abort()
}

/** 与后端 `service.CANCELLED_BY_USER` 同一句 —— 本地补的标记要和落库的正文一致 */
const TERMINATED = '〔已由用户终止〕'

// 代码工作区状态：非 ready 时输入框禁用，顶部状态条显示进度（准备中… / 异常+重试）
const workspaceStatus = ref<WorkspaceStatus>('pending')
const workspaceBusy = ref(false)
const workspaceReady = computed(() => workspaceStatus.value === 'ready')
const workspacePreparing = computed(
  () => workspaceStatus.value === 'pending' || workspaceStatus.value === 'provisioning',
)

/** 轮询句柄：非响应式，切会话/结束时必须停，否则旧会话的轮询会覆盖新会话的状态。 */
let pollTimer = 0

function stopWorkspacePoll() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = 0
  }
}

// 左侧会话栏 / 右侧标签栏：宽度可拖、可收起，宽度与收起状态都记在 localStorage（见 splitter.ts）
const {
  width: sidebarWidth,
  collapsed: sidebarCollapsed,
  min: sidebarMin,
  max: sidebarMax,
  onGripDown: sidebarGripDown,
  onGripMove: sidebarGripMove,
  onGripUp: sidebarGripUp,
  onGripKey: sidebarGripKey,
  reset: resetSidebarWidth,
  toggle: toggleSidebar,
} = usePanelWidth({
  key: 'ui.sidebar',
  defaultWidth: 260,
  min: 180,
  max: 480,
  // 左栏是导航：宽度记住，但**收起状态不记** —— 每次打开界面都该看到会话列表
  persistCollapsed: false,
})
const {
  width: rightWidth,
  collapsed: panelCollapsed,
  min: rightMin,
  max: rightMax,
  onGripDown: rightGripDown,
  onGripMove: rightGripMove,
  onGripUp: rightGripUp,
  onGripKey: rightGripKey,
  reset: resetRightWidth,
  toggle: togglePanel,
} = usePanelWidth({
  key: 'ui.right',
  defaultWidth: 360,
  min: 260,
  max: 720,
  invert: true,
})

// 右侧栏：代码 / 记忆 / PR / Token。初始固定为代码，之后可自由切换。
type PanelTab = 'code' | 'memory' | 'pulls' | 'usage' | 'environment'
const rightTab = ref<PanelTab>('code')
// 方案链接里展开的步骤（按 index 记）：随会话切换重置
const expandedSteps = ref<number[]>([])
// 右侧栏「全屏」（面板盖满整个窗口）：临时状态，不持久化
const panelFullscreen = ref(false)
// 左下角的设置入口：设置**整页工作台**（左菜单按权限显示）。
//
// 两处刻意的做法：
// - 切页时聊天区是 `v-show` 藏起来而不是 `v-if` 卸掉 —— 正在跑的流还在往 App 的状态里写，
//   卸掉 DOM 再挂回来没意义，反而多一堆空引用要防；
// - 「在哪一页」记在 URL hash 上（见 `viewState.ts`），刷新后回到原来那页 ——
//   用户口径：「刚才在设置页面，刷新了一下还在设置页面才是对的」。
const initialView = readView()
const view = ref<AppView>(initialView.view)
const settingsPanel = ref<SettingsPanel>(initialView.panel)
watch([view, settingsPanel], () => writeView(view.value, settingsPanel.value))
// 从计划步骤点「涉及文件」跳过来时用：at 只用来区分同一路径的重复点击（否则 watch 不触发）

// 流式进行中的活动提示：请求跑完前一直转，用户据此判断「还在跑 / 已经跑完」
const activity = ref('正在思考')

// 新建对话：从当前用户的仓库目录选择
const pendingRepo = ref(false)
const registeredRepositories = ref<RegisteredRepository[]>([])
const catalogLoading = ref(false)
const catalogError = ref('')
let catalogRevision = 0
const newRepositories = ref<RepositoryBindingInput[]>([{ repository_id: 0 }])
const sessionRepositories = ref<SessionRepository[]>([])
const browseRepositoryId = ref<number>()
const selectedRepoId = computed(() => selectedRepositoryId(sessionRepositories.value, browseRepositoryId.value))
const browsedRepositories = new Map<string, number>()

function selectBrowseRepository(id: number) {
  browseRepositoryId.value = id
  if (currentId.value) browsedRepositories.set(currentId.value, id)
}
const repositoriesLoaded = ref(false)
const repositoryListError = ref('')
let repositoryListRevision = 0
const repositoryDialog = ref<{
  sessionId: string
  input: RepositoryBindingInput
  saving: boolean
  error: string
} | null>(null)

watch(currentId, async (id) => {
  const revision = ++repositoryListRevision
  repositoriesLoaded.value = false
  sessionRepositories.value = []
  browseRepositoryId.value = undefined
  repositoryListError.value = ''
  if (!id) return
  try {
    const result = await getSessionRepositories(id)
    if (id === currentId.value && revision === repositoryListRevision) {
      repositoriesLoaded.value = true
      sessionRepositories.value = result
      const saved = browsedRepositories.get(id)
      if (result.some(repo => repo.id === saved)) browseRepositoryId.value = saved
      else browsedRepositories.delete(id)
    }
  } catch (error) {
    if (id === currentId.value && revision === repositoryListRevision) {
      repositoryListError.value = (error as Error).message
    }
  }
})

function openRepositoryDialog(sessionId: string) {
  repositoryDialog.value = { sessionId, input: { repository_id: 0 }, saving: false, error: '' }
}

function closeRepositoryDialog() {
  if (!repositoryDialog.value?.saving) repositoryDialog.value = null
}

async function saveRepositoryBinding() {
  const dialog = repositoryDialog.value
  if (!dialog || dialog.saving || !dialog.input.repository_id || catalogLoading.value || catalogError.value) return
  dialog.saving = true
  dialog.error = ''
  try {
    const result = await bindSessionRepository(dialog.sessionId, {
      repository_id: dialog.input.repository_id,
    })
    if (currentId.value === dialog.sessionId) {
      repositoryListRevision += 1
      repositoriesLoaded.value = true
      sessionRepositories.value = result
      repositoryListError.value = ''
    }
    repositoryDialog.value = null
    setNotice('仓库已添加')
  } catch (error) {
    dialog.error = (error as Error).message
  } finally {
    dialog.saving = false
  }
}

// 一次性提示（如「该仓库已有会话，已打开它」）：几秒后自己消失，不用点
const notice = ref('')
let noticeTimer: ReturnType<typeof setTimeout> | undefined

function setNotice(text: string) {
  notice.value = text
  clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => (notice.value = ''), 6000)
}

// ---------------------------------------------------------------------------
// 初次加载恢复上次的页面
// ---------------------------------------------------------------------------

/** 上次打开的会话；空串表示没有（或已失效被清掉）。 */
const LAST_SESSION_KEY = 'ui.lastSessionId'
/** 上次停在「新建对话」页（用户点了「＋ 新对话」还没开始时）。 */
const NEW_CHAT_KEY = 'ui.newChatPending'
/** 消息上要不要显示 token 角标（默认显示：藏起来等于没做）。 */
const SHOW_USAGE_KEY = 'ui.showMessageUsage'

// 认证门禁：authReady 前不启动会话加载；authUser 为空时只渲染登录页。
const authReady = ref(false)
const authUser = ref<AuthUser | null>(null)
watch([() => authUser.value?.id, view, pendingRepo, () => repositoryDialog.value?.sessionId],
  async ([userId, currentView, creating, binding], [previousUser]) => {
    const revision = ++catalogRevision
    if (userId !== previousUser) registeredRepositories.value = []
    if (!userId || currentView !== 'chat' || (!creating && !binding)) {
      catalogLoading.value = false
      return
    }
    catalogLoading.value = true
    catalogError.value = ''
    try {
      const result = await listRegisteredRepositories()
      if (revision === catalogRevision) registeredRepositories.value = result
    } catch (error) {
      if (revision === catalogRevision) catalogError.value = (error as Error).message
    } finally {
      if (revision === catalogRevision) catalogLoading.value = false
    }
  },
)

function openRepositorySettings() {
  closeRepositoryDialog()
  settingsPanel.value = 'repositories'
  view.value = 'settings'
}
const accountOpen = ref(false)
const accountProfile = ref<MyProfile | null>(null)
const accountLoading = ref(false)
const accountError = ref('')

function closeAccountMenu() {
  accountOpen.value = false
}

function onAccountMenuKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') closeAccountMenu()
}

async function loadAccountProfile() {
  if (accountProfile.value || accountLoading.value) return
  accountLoading.value = true
  accountError.value = ''
  try {
    accountProfile.value = await getMyProfile()
  } catch (exc: any) {
    accountError.value = exc?.message ?? '账号详情加载失败'
  } finally {
    accountLoading.value = false
  }
}

function openAccountDetails(expandFirst = false) {
  if (expandFirst) sidebarCollapsed.value = false
  accountOpen.value = true
  void loadAccountProfile()
}

function toggleAccountDetails() {
  if (accountOpen.value) {
    closeAccountMenu()
    return
  }
  openAccountDetails()
}

function accountDate(value: string | null | undefined): string {
  if (!value) return '—'
  return new Date(value).toLocaleString()
}

function accountRoleLabel(role: string | undefined): string {
  return role === 'admin' ? '管理员' : '成员'
}

function enterWorkspace(user: AuthUser) {
  authUser.value = user
  authReady.value = true
  if (user.must_change_password) return
  void reloadSessions().then(restoreLastView)
}

async function bootstrapAuth() {
  try {
    await getAuthConfig()
    const user = await getAuthMe()
    authUser.value = user
  } catch (exc) {
    console.error(exc)
    authUser.value = null
  } finally {
    authReady.value = true
  }
  if (authUser.value && !authUser.value.must_change_password) {
    await reloadSessions()
    await restoreLastView()
  }
}

function passwordChanged(user: AuthUser) {
  authUser.value = user
  void reloadSessions().then(restoreLastView)
}

async function leaveWorkspace() {
  try {
    await logout()
  } finally {
    accountOpen.value = false
    accountProfile.value = null
    accountError.value = ''
    authUser.value = null
    sessionRename.value = null
    messages.value = []
    sessions.value = []
    currentId.value = ''
    composerDrafts.value = {}
  }
}

/** localStorage 在隐私模式 / 被禁时会抛异常：读不到、写不进都只当「没记住」。 */
function readPref(key: string): string {
  try {
    return localStorage.getItem(key) ?? ''
  } catch {
    return ''
  }
}

function writePref(key: string, value: string): void {
  try {
    if (value) localStorage.setItem(key, value)
    else localStorage.removeItem(key)
  } catch {
    /* 记不住就算了：恢复不了也照常用 */
  }
}

/** 消息上要不要显示 token 角标。默认显示 —— 藏起来等于没做；嫌吵可以在此关掉，
 * 选择记在本地（与侧栏宽度同一套 `readPref` / `writePref`）。 */
const showUsage = ref(readPref(SHOW_USAGE_KEY) !== '0')

watch(showUsage, (on) => {
  writePref(SHOW_USAGE_KEY, on ? '1' : '0')
})

/**
 * 初次加载恢复上次的页面：优先回到上次打开的会话（直接复用 ``openSession`` —— 历史、方案、
 * 「本轮还在跑就接回直播」、工作区准备都在那一条路径上）；上次停在「新建对话」页就回到那一页。
 *
 * 会话已被删 / 已失效时**清掉记录**、复位到欢迎页并给一条轻提示 —— 不能让用户停在一个
 * 打不开的页面上，也不能每次刷新都再试一遍同一个死会话。
 */
async function restoreLastView() {
  if (readPref(NEW_CHAT_KEY) === '1') {
    startNewChat()
    return
  }
  const id = readPref(LAST_SESSION_KEY)
  if (!id) return
  try {
    await openSession(id)
  } catch {
    writePref(LAST_SESSION_KEY, '')
    currentId.value = ''
    messages.value = []
    resetWorkspace()
    resetPanels()
    setNotice('上次打开的会话已失效，已回到列表')
  }
}

const msgBox = ref<HTMLElement | null>(null)

async function reloadSessions() {
  try {
    sessions.value = await listSessions(showAllSessions.value && authUser.value?.role === 'admin')
  } catch (e) {
    console.error(e)
  }
}

async function toggleAllSessions() {
  showAllSessions.value = !showAllSessions.value
  await reloadSessions()
}

/** 离底部多少像素以内算「还贴着底」：用户往上翻之后，流式内容就不要再把他拽回来。 */
const STICK_BOTTOM_PX = 48

/** 离底部超过这段距离算「用户翻上去了」：显示回到最新的圆钮。 */
const JUMP_LATEST_PX = 80
/** 视口是否还贴着底（与 ``STICK_BOTTOM_PX`` 分开：48 是「别把我拽回去」的容忍，80 是按钮的显隐线）。 */
const atBottom = ref(true)

/** 视口是不是还贴着消息区的底？拿不到元素时按「是」算（首次进来本来就要跟到底）。 */
function nearBottom(): boolean {
  const el = msgBox.value
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= STICK_BOTTOM_PX
}

/**
 * 把消息区滚到底。
 *
 * 同一个 tick 里的多次调用合并成一次（滚动要等 DOM 更新完，重复调度只是白跑）；
 * 另外调用方可以用 `stick=false` 主动放弃这一次 —— 用户正在往上翻历史时，
 * 每 100ms 被拽回底部比掉帧更难受。
 */
let scrollQueued = false
function scrollToBottom(stick = true) {
  if (!stick || scrollQueued) return
  scrollQueued = true
  nextTick(() => {
    scrollQueued = false
    const el = msgBox.value
    if (el) {
      el.scrollTop = el.scrollHeight
      atBottom.value = true
    }
  })
}

/** 点圆钮：平滑回到底部；按钮先收起，落底后由 scroll 事件重新校准。 */
function jumpToLatest() {
  const el = msgBox.value
  atBottom.value = true
  if (!el) return
  el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
}

/**
 * 准备代码工作区：轮询状态条 + 等后端建完。
 *
 * 两条通道缺一不可：POST 是**阻塞到就绪**的那条（成功/失败的最终结论由它给），
 * 轮询只负责过程中的动态展示 —— 后台建的进度本来就不在 POST 的响应里。
 */
async function prepareWorkspace(id: string) {
  workspaceBusy.value = true
  workspaceStatus.value = 'provisioning'
  stopWorkspacePoll()
  pollTimer = window.setInterval(async () => {
    try {
      const detail = await getSession(id)
      // 用户可能已经切走：旧会话的状态不许盖到新会话上
      if (currentId.value !== id) return
      workspaceStatus.value = detail.workspace_status
      if (detail.workspace_status !== 'pending' && detail.workspace_status !== 'provisioning') {
        stopWorkspacePoll()
      }
    } catch {
      // 单次轮询失败不打断：网络抖动不该让状态条卡在「准备中」
    }
  }, 1500)

  try {
    await ensureWorkspace(id)
    if (currentId.value === id) workspaceStatus.value = 'ready'
  } catch {
    if (currentId.value === id) workspaceStatus.value = 'failed'
  } finally {
    stopWorkspacePoll()
    if (currentId.value === id) workspaceBusy.value = false
  }
}

function retryWorkspace() {
  if (currentId.value) prepareWorkspace(currentId.value)
}

function startNewChat() {
  abortCurrentStream()
  stopping.value = false
  // 记住「停在新建对话页」；同时清掉上次会话，免得下次加载又把它打开
  writePref(NEW_CHAT_KEY, '1')
  writePref(LAST_SESSION_KEY, '')
  pendingRepo.value = true
  newRepositories.value = [{ repository_id: 0 }]
  messages.value = []
  currentId.value = ''
  // 会话号清空后旧流再也复位不了 loading，这里自己收：否则「开始」按钮会一直禁用
  loading.value = false
  resetWorkspace()
  resetPanels()
}

/** 切走会话：停掉轮询、状态归位，别让旧会话的进度残留到新会话上。 */
function resetWorkspace() {
  stopWorkspacePoll()
  workspaceBusy.value = false
  workspaceStatus.value = 'pending'
}

async function confirmNewChat() {
  if (loading.value || catalogLoading.value || catalogError.value || newRepositories.value.some((repo) => !repo.repository_id)) return
  loading.value = true
  try {
    const created = await createSession(newRepositories.value)
    writePref(LAST_SESSION_KEY, created.sessionId)
    writePref(NEW_CHAT_KEY, '')
    currentId.value = created.sessionId
    pendingRepo.value = false
    messages.value = []
    resetPanels()
    await reloadSessions()
    // 不 await：接口已返回，剩下的准备进度交给状态条。
    void prepareWorkspace(created.sessionId)
  } catch (e: any) {
    createError.value = e.message ?? '创建会话失败'
  } finally {
    loading.value = false
  }
}

function recordToMessage(r: RecordItem): Message | null {
  if (r.type === 'plan') {
    const plan = planFromRecord(r)
    return {
      role: 'assistant',
      parts: plan ? [{ kind: 'plan', plan }] : [],
      at: r.created_at,
      recordId: r.id,
    }
  }
  if (r.type === 'review') {
    const review = r.extra?.review as ReviewInfo | undefined
    return review
      ? {
          role: 'assistant',
          parts: [{ kind: 'review', review }],
          at: r.created_at,
          recordId: r.id,
        }
      : null
  }
  if (r.type !== 'user' && r.type !== 'assistant') return null
  return {
    role: r.type === 'user' ? 'user' : 'assistant',
    parts: partsOf(r),
    at: r.created_at,
    usage: r.usage ?? undefined,
    changes: (r.extra?.changes as ChangesInfo | undefined) ?? undefined,
    // 旧归档只在 extra 中保存逻辑轮次。卡片和用户消息独立展示。
    runId: r.type === 'assistant'
      ? r.run_id ?? (typeof r.extra?.run_id === 'string' ? r.extra.run_id : undefined)
      : undefined,
    elapsedMs:
      typeof r.extra?.elapsed_ms === 'number' && r.extra.elapsed_ms >= 0
        ? r.extra.elapsed_ms
        : undefined,
    recordId: r.id,
  }
}

/** 老记录没有持久化耗时：用相邻 user / assistant 时间补齐，仍以已有 elapsedMs 为准。 */
function fillElapsedFromUser(items: Message[]): void {
  let userAt = ''
  for (const item of items) {
    if (item.role === 'user') {
      userAt = item.at
      continue
    }
    if (
      !userAt ||
      item.elapsedMs !== undefined ||
      !item.parts.some((part) => part.kind === 'text')
    ) {
      continue
    }
    const started = Date.parse(userAt)
    const ended = Date.parse(item.at)
    if (Number.isFinite(started) && Number.isFinite(ended)) {
      item.elapsedMs = Math.max(0, ended - started)
    }
  }
}

async function openSession(id: string) {
  abortCurrentStream()
  stopping.value = false
  // 记住这次打开的会话（初次加载就用它恢复）
  writePref(LAST_SESSION_KEY, id)
  writePref(NEW_CHAT_KEY, '')
  currentId.value = id
  readOnlySessionId.value = sessions.value.some((s) => s.session_id === id && s.read_only) ? id : ''
  archivedSessionId.value = sessions.value.some((s) => s.session_id === id && s.status === 'archived') ? id : ''
  pendingRepo.value = false
  // 上一条提示说的是上一个动作，切会话后就过期了（复用流程在 openSession 之后自己再设）
  notice.value = ''
  // 换会话就把「显示更早」的展开量收回默认值
  visibleTail.value = VISIBLE_TAIL
  clarification.value = null
  pendingInterrupt.value = null
  pendingInterruptOpen.value = false
  resetPanels()
  resetWorkspace()
  // 上一个会话的流若还在收尾，它的 finally 不会再碰 loading（会话号对不上了）；这里复位，
  // 下面若发现本轮真在跑会重新置回 true
  loading.value = false
  messages.value = []
  hasMoreHistory.value = false
  nextBeforeId.value = null
  // 会话详情拉不到不该挡住历史消息，故单独兜住
  const detail = await getSession(id).catch(() => null)
  if (currentId.value !== id) return
  if (detail?.status === 'archived') archivedSessionId.value = id
  if (detail?.read_only) readOnlySessionId.value = id
  let page
  try {
    page = await getRecords(id, null, 20, viewingArchive.value)
  } catch (err) {
    if (currentId.value === id) setNotice(err instanceof Error ? err.message : String(err))
    return
  }
  if (currentId.value !== id) return
  hasMoreHistory.value = page.has_more
  nextBeforeId.value = page.next_before_id
  // 用户 / 助手 / 方案 / 审查都进聊天流；方案与审查以链接卡片出现。
  const history = page.items.map(recordToMessage)
    .filter((m): m is Message => m !== null && m.parts.length > 0)
  messages.value = prependHistory(history, [])
  fillElapsedFromUser(messages.value)
  visibleTail.value = VISIBLE_TAIL
  scrollToBottom()
  if (viewingArchive.value) return
  if (viewingOtherUser.value) {
    if (detail?.running && detail.execution_id) void attachRunning(id, detail.execution_id, detail.run_id)
    return
  }
  try {
    clarification.value = await getClarification(id)
  } catch {
    clarification.value = null
  }
  let executionId = detail?.running ? detail.execution_id : null
  let runId = detail?.run_id
  try {
    const pending = await getPendingInterrupt(id)
    if (currentId.value !== id) return
    if (pending?.resume_execution_id) {
      executionId = pending.resume_execution_id
      runId = pending.run_id
    } else {
      pendingInterrupt.value = pending
      pendingInterruptOpen.value = pending !== null
    }
  } catch (error) {
    if (currentId.value !== id) return
    setNotice(error instanceof Error ? error.message : String(error))
  }
  // 已暂停时只展示数据库中的中断，不能重放旧流覆盖新状态。
  if (currentId.value !== id) return
  if (executionId && !pendingInterrupt.value) void attachRunning(id, executionId, runId)
  // 已就绪就别再碰工作区（免得白等一次重连）；异常态只显示重试，不自动重踢
  if (detail?.workspace_status === 'ready' || detail?.workspace_status === 'failed') {
    workspaceStatus.value = detail.workspace_status
  } else {
    void prepareWorkspace(id)
  }
}

const archiveDialog = ref<{ sessionId: string; preflight: ArchivePreflight; error: string } | null>(null)

async function archiveSession(id: string, confirmedVersion?: string, resume = false) {
  if (archivingId.value) return
  archivingId.value = id
  try {
    if (!confirmedVersion) {
      const preflight = await getArchivePreflight(id)
      if (preflight.tasks.length) {
        archiveDialog.value = { sessionId: id, preflight, error: '' }
        return
      }
    }
    const successor = await submitArchive(id, confirmedVersion, resume)
    archiveDialog.value = null
    await reloadSessions()
    if (successor) await openSession(successor)
    else if (currentId.value === id) await openSession(id)
    setNotice(successor ? '已归档并续接到新会话' : '已归档')
  } catch (err) {
    const error = err instanceof Error ? err.message : String(err)
    if (archiveDialog.value?.sessionId === id) archiveDialog.value.error = error
    else setNotice(error)
  } finally {
    archivingId.value = ''
  }
}

const branchDialog = ref<{ sessionId: string; recordId?: number; busy: boolean; error: string } | null>(null)

function openBranchDialog(recordId?: number) {
  if (!currentId.value || viewingOtherUser.value) return
  branchDialog.value = { sessionId: currentId.value, recordId, busy: false, error: '' }
}

function closeBranchDialog() {
  if (!branchDialog.value?.busy) branchDialog.value = null
}

async function confirmBranchSession() {
  const dialog = branchDialog.value
  if (!dialog || dialog.busy) return
  dialog.busy = true
  dialog.error = ''
  try {
    const id = await branchSession(dialog.sessionId, dialog.recordId)
    branchDialog.value = null
    await reloadSessions()
    await openSession(id)
    setNotice('已创建分支会话')
  } catch (error) {
    dialog.error = (error as Error).message
  } finally {
    dialog.busy = false
  }
}

async function removeSession(id: string) {
  await destroySession(id)
  clearComposer(id)
  if (currentId.value === id) {
    writePref(LAST_SESSION_KEY, '')
    currentId.value = ''
    messages.value = []
    clarification.value = null
    pendingRepo.value = false
    loading.value = false
    resetWorkspace()
    resetPanels()
  }
  await reloadSessions()
}

function sessionTitle(s: SessionItem): string {
  return s.title || s.repositories.map(repo => repo.full_name).join(' · ') || '未命名会话'
}

async function startSessionRename(session: SessionItem) {
  if (sessionRename.value?.saving) return
  sessionRename.value = { sessionId: session.session_id, title: session.title ?? '', error: '', saving: false }
  await nextTick()
  sessionTitleInputs.value[0]?.focus()
  sessionTitleInputs.value[0]?.select()
}

function cancelSessionRename() {
  if (!sessionRename.value?.saving) sessionRename.value = null
}

async function saveSessionRename() {
  const edit = sessionRename.value
  if (!edit || edit.saving) return
  if (!/^[A-Za-z_-][A-Za-z0-9_-]*$/.test(edit.title)) {
    edit.error = '仅允许英文字母、数字、下划线和中划线，且不能以数字开头。'
    return
  }

  edit.saving = true
  try {
    const title = await renameSession(edit.sessionId, edit.title)
    if (sessionRename.value !== edit) return
    const session = sessions.value.find((item) => item.session_id === edit.sessionId)
    if (session) session.title = title
    sessionRename.value = null
  } catch (error) {
    edit.error = error instanceof Error ? error.message : '会话改名失败'
  } finally {
    edit.saving = false
  }
}


// ---------------- 计划面板 ----------------

const STEP_LABEL: Record<string, string> = {
  pending: '待办',
  running: '进行中',
  done: '完成',
  failed: '失败',
}

const PLAN_LABEL: Record<string, string> = {
  awaiting_confirmation: '待确认',
  pending: '待实施',
  executing: '实施中',
  done: '已完成',
  failed: '实施失败',
  superseded: '已替代',
  closed: '已删除',
}

/** 工具名 → 活动描述。只说「在做什么」，不提是谁在做 —— 唯一的例外是 `task` 那一格，
 * 派出去的是谁直接决定它在做什么，所以走下面那张按角色的表。 */
const TOOL_ACTIVITY: Record<string, string> = {
  execute: '正在执行命令',
  read_file: '正在读取文件',
  write_file: '正在写入文件',
  edit_file: '正在修改代码',
  grep: '正在检索代码',
  glob: '正在查找文件',
  write_todos: '正在整理任务',
  create_plan: '正在保存方案',
  get_plan: '正在读取方案',
  updatePlanStatus: '正在更新方案状态',
  recordPlanStep: '正在更新步骤验收',
  update_step_definition: '正在调整步骤依赖和读写范围',
  web_search_tool: '正在联网检索',
  fetch_url: '正在抓取网页',
  create_pr: '正在提交 PR',
  comment_pr: '正在评论 PR',
  get_pr_info: '正在查询 PR',
  task: '正在处理子任务',
}

/** 子智能体角色 → 活动描述（`task` 帧上带了角色才查得到）。表里没有的角色落回上面
 * 那格的泛化文案，将来加了新角色也不会空着。 */
const SUBAGENT_ACTIVITY: Record<string, string> = {
  planner: '正在规划',
  coder: '正在编码',
  reviewer: '正在评审',
}

/** 方案里已完成的步数（方案链接上的「3/7」用它）。 */
function planDone(info: PlanInfo): number {
  return info.steps.filter((s) => s.status === 'done').length
}

function stepLabel(status: string): string {
  return STEP_LABEL[status] ?? status
}

function planLabel(status: string): string {
  return PLAN_LABEL[status] ?? status
}

function toggleStep(index: number) {
  expandedSteps.value = expandedSteps.value.includes(index)
    ? expandedSteps.value.filter((i) => i !== index)
    : [...expandedSteps.value, index]
}

const activeTab = computed<PanelTab>(
  () => rightTab.value,
)

/**
 * 右侧标签（竖着排）。
 *
 * **加标签只往这张表里加一项** —— 模板是 `v-for` 渲染的，不用动结构。
 *
 * 「计划」不再在这里：方案改成聊天流里的一条链接（面板取消，2026-10-06）。第二批加的
 * 是「仓库记忆 / PR」，最后加的是「Token」（本会话消耗，只读聚合）。
 */
const panelTabs = computed<
  { key: PanelTab; label: string; dot?: string }[]
>(() => [
  { key: 'code', label: '代码' },
  { key: 'memory', label: '记忆' },
  { key: 'pulls', label: 'PR' },
  { key: 'usage', label: 'Token' },
  { key: 'environment', label: '环境变量' },
])

/**
 * 点竖标签：切过去并展开；**再点当前标签＝收起**（2026-10-21 用户口径）。
 * 「本轮改动」内嵌页开着时，点任意标签先关掉那一页、再切过去。
 */
function selectTab(tab: PanelTab) {
  if (changesPage.value || activeResource.value) {
    changesPage.value = null
    activeResource.value = null
    rightTab.value = tab
    panelCollapsed.value = false
    return
  }
  if (tab === rightTab.value && !panelCollapsed.value) {
    panelCollapsed.value = true
    return
  }
  rightTab.value = tab
  panelCollapsed.value = false
}

function selectCodeTab() {
  activeResource.value = null
  changesPage.value = null
  rightTab.value = 'code'
  panelCollapsed.value = false
}

/** 右侧栏全屏：面板用 `position: fixed; inset: 0` 盖满窗口。收起态点它会先展开 —— 否则
 * 「全屏」只剩一条 44px 的标签条，看不出全屏。Esc 也能退出（见下面的监听）。 */
function togglePanelFullscreen() {
  panelFullscreen.value = !panelFullscreen.value
  if (panelFullscreen.value) panelCollapsed.value = false
}

/**
 * 设置页「基本设置」里的「恢复默认布局」：两个栏宽回默认、两侧都展开、退出右栏全屏。
 *
 * 宽度与收起状态都由 `usePanelWidth` 的 watcher 落盘（见 splitter.ts），这里只改状态 ——
 * 不自己动 localStorage，免得和拖拽那条路径写出两套口径。
 */
function resetLayout() {
  resetSidebarWidth()
  resetRightWidth()
  sidebarCollapsed.value = false
  panelCollapsed.value = false
  panelFullscreen.value = false
}

function onFullscreenKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') panelFullscreen.value = false
}

// 只在全屏期间挂监听：平时不留一个全局 keydown
watch(panelFullscreen, (on) => {
  if (on) window.addEventListener('keydown', onFullscreenKeydown)
  else window.removeEventListener('keydown', onFullscreenKeydown)
})

// 方案里的文件路径 → 仓库内相对路径。模型写的路径三种形态都有（`src/a.py`、
// `/ai_coding/project/<repo>/src/a.py`、`./src/a.py`），把沙箱那层前缀剥掉就行。
function planPathToRepoPath(path: string): string {
  return path
    .trim()
    .replace(/^\/ai_coding\/project\/[^/]+\//, '')
    .replace(/^\/ai_coding\/project\//, '')
    .replace(/^\.?\/*/, '')
}

// 方案步骤里的「涉及文件」→ 切到代码标签并打开它（同一路径连点两次也重开）
function openCodeFile(path: string) {
  openResource({ kind: 'workspace', path: planPathToRepoPath(path), ref: '', line: null })
}

/** 切会话时把面板与各种「展开态」复位：跳转目标、方案步骤、待办折叠。 */
function resetPanels() {
  resourceTabs.value = []
  activeResource.value = null
  changesPage.value = null
  expandedSteps.value = []
  // 折叠态按「消息下标 + 文本」记，跨会话留着会让新会话的同位项莫名是展开的
  todoOpen.value = {}
}

/** 复制文本：优先 clipboard API，不可用时退回 execCommand（旧环境 / 非安全上下文）。 */
async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    try {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      const ok = document.execCommand('copy')
      ta.remove()
      return ok
    } catch {
      return false
    }
  }
}

const replyCopyFeedback = shallowRef<{ message: Message; copied: boolean } | null>(null)

function canCopyReply(message: Message): boolean {
  return message.role === 'assistant' && Boolean(message.at) &&
    message.parts.some((part) => part.kind === 'text' && Boolean(part.content.trim()))
}

async function copyReply(message: Message) {
  const text = groupText(message.parts.filter((part) => part.kind === 'text'))
  const feedback = { message, copied: await copyText(text) }
  replyCopyFeedback.value = feedback
  window.setTimeout(() => {
    if (replyCopyFeedback.value === feedback) replyCopyFeedback.value = null
  }, 1200)
}

/**
 * 代码块复制按钮的点击委托。
 *
 * 按钮是 v-html 出来的，不归 Vue 管、挂不了 @click，只能在容器上统一收事件。
 */
async function onMessagesClick(e: MouseEvent) {
  const btn = (e.target as HTMLElement | null)?.closest<HTMLButtonElement>('.code-copy')
  if (!btn) {
    onResourceLink(e)
    return
  }
  const code = btn.closest('.code-block')?.querySelector('code')?.textContent ?? ''
  const ok = await copyText(code)
  btn.textContent = ok ? '已复制 ✓' : '复制失败'
  btn.classList.toggle('done', ok)
  // 连点只留最后一个定时器，否则先前那个会把文案提前复原
  const prev = Number(btn.dataset.timer ?? 0)
  if (prev) clearTimeout(prev)
  btn.dataset.timer = String(
    window.setTimeout(() => {
      btn.textContent = '复制'
      btn.classList.remove('done')
      btn.dataset.timer = '0'
    }, 1200),
  )
}

function onResourceLink(event: MouseEvent) {
  if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
      event.shiftKey || event.altKey || !currentId.value) return
  const anchor = (event.target as Element | null)?.closest<HTMLAnchorElement>('a[href]')
  if (!anchor || anchor.hasAttribute('download') || anchor.hasAttribute('data-open-original')) return
  const link = sessionResourceLink(anchor.getAttribute('href') ?? '', currentId.value, location.origin, sessionRepositories.value)
  if (!link) return
  event.preventDefault()
  openResource(link)
}

/** 流式渲染节流间隔：分片先进缓冲，显示层最多这么频繁地整篇重渲染一次。 */
const RENDER_INTERVAL_MS = 100

/**
 * 把一条 assistant 消息接上流：正文攒着按间隔刷新，并处理工具 / 待办 / 方案事件。
 *
 * 「发一条新消息」与「接回正在跑的那一轮」走同一套 —— 两处各写一遍事件分支，
 * 迟早只改其中一处。
 */
function attachStream(msg: Message, isCurrent: () => boolean) {
  // 分片先攒着，按间隔统一落进消息里：每来一个分片就把整篇重渲染太费。
  type PendingChunk = TextPart | ProgressPart | Omit<ReasoningPart, 'id'>
  let pending: PendingChunk[] = []
  let timer = 0
  const lastPart = () => {
    for (let index = msg.parts.length - 1; index >= 0; index--) {
      const part = msg.parts[index]
      if (part && isFlowPart(part)) return part
    }
  }
  const flush = () => {
    if (timer) {
      clearTimeout(timer)
      timer = 0
    }
    // 先判断用户还在不在底部：下面一置底，scrollTop 就到底了，事后再读永远算「在底部」
    const current = isCurrent()
    const stick = current && nearBottom()
    for (const chunk of pending) {
      const last = lastPart()
      if (chunk.kind === 'text') {
        pushText(msg.parts, chunk.content)
      } else if (chunk.kind === 'reasoning') {
        if (last?.kind === 'reasoning' && last.agent === chunk.agent) last.content += chunk.content
        else msg.parts.push({ ...chunk, id: ++reasoningSequence })
      } else if (last?.kind === 'progress_text' && last.source === chunk.source) {
        last.content += chunk.content
      } else {
        msg.parts.push(chunk)
      }
    }
    pending = []
    // 这一块太长了就在安全点封口，下一帧只重渲染新块；不封口的话整条回复每 100ms 重渲染一次
    splitLongText(msg.parts)
    scrollToBottom(stick)
  }
  const schedule = () => {
    if (!timer) timer = window.setTimeout(flush, RENDER_INTERVAL_MS)
  }
  const queue = (chunk: PendingChunk) => {
    pending.push(chunk)
    schedule()
  }
  const append = (content: string) => queue({ kind: 'text', content })
  const clearTemporary = () => {
    pending = pending.filter((chunk) => chunk.kind === 'text')
    msg.parts = msg.parts.filter((part) => part.kind !== 'progress_text' && part.kind !== 'reasoning')
    flush()
  }
  const onEvent = (ev: ChatEvent) => {
    if (ev.type === 'progress_text' && ev.content) {
      activity.value = '正在处理'
      queue({ kind: 'progress_text', source: `main:${ev.run_id ?? ''}`, content: ev.content })
    } else if (ev.type === 'ai' && ev.content) {
      activity.value = '正在生成回答'
      // ai 是本轮完整正文。替换已加载的草稿，保留卡片、待办和子树。
      flush()
      msg.parts = msg.parts.filter((part) => part.kind !== 'text')
      const last = lastPart()
      if (last?.kind === 'progress_text' && last.source.startsWith('main:') &&
          last.content.trim() === ev.content.trim()) {
        msg.parts.splice(msg.parts.indexOf(last), 1)
      }
      // 同步换入完整正文，避免先清空快照、等下一次定时刷新才出现答案。
      pushText(msg.parts, ev.content)
      splitLongText(msg.parts)
      scrollToBottom(nearBottom())
    } else if (ev.type === 'reasoning' && ev.content) {
      // 思考只在前端攒着，后端不落库；主控与子智能体都发，按角色分段
      const agent = ev.agent || 'main'
      activity.value =
        agent === 'main' ? '正在思考' : `正在思考（${reasoningAgentLabel(agent)}）`
      queue({ kind: 'reasoning', agent, content: ev.content })
    } else if (ev.type === 'todos') {
      // 待办树永远画在正文下面，这里不用抢在正文前头落地
      pushTodos(msg.parts, ev.items ?? [])
      // todo 帧可能前后没有 text/reasoning 分片；必须主动进入同一渲染调度。
      schedule()
    } else if (ev.type === 'tool') {
      // 委派帧带了角色就先按角色说（「正在编码」），其余照工具名说，不认识再退回泛化文案
      activity.value =
        SUBAGENT_ACTIVITY[ev.agent ?? ''] ?? TOOL_ACTIVITY[ev.name ?? ''] ?? '正在处理'
    } else if (ev.type === 'plan') {
      const plan = ev.plan ?? null
      const existing = plan && messages.value.find((m) => planPart(m)?.plan_id === plan.plan_id)
      pushPlan((existing || msg).parts, plan)
    } else if (ev.type === 'plan_closed' && ev.plan_id !== undefined) {
      for (const message of messages.value) {
        if (planPart(message)?.plan_id === ev.plan_id) pushPlan(message.parts, null)
      }
    } else if (ev.type === 'review' && ev.review) {
      pushReview(msg.parts, ev.review)
      schedule()
    } else if (ev.type === 'run' && ev.run) {
      pushRun(msg.parts, ev.run)
      const run = ev.run
      const kind = handoffNarration(run)
      if (kind === 'reasoning' && run.content) {
        queue({ kind, agent: run.agent || run.name || '子智能体', content: run.content })
      } else if (kind === 'progress_text' && run.content) {
        queue({ kind, source: `handoff:${run.run_id}`, content: run.content })
      }
    } else if (ev.type === 'usage') {
      // 本轮的账：后端落在正文之后发，所以它天然贴在回复末尾。不参与「正文/待办」的块序列
      // —— 它是这条消息的**属性**，不是一段内容（渲染在时间那一行上面）。
      msg.usage = ev.usage ?? null
      if (ev.record_id !== undefined) msg.recordId = ev.record_id
    } else if (ev.type === 'changes') {
      // 这一轮改了什么：同样贴在这条消息上（只有建成 PR 的轮次才发这一帧）
      msg.changes = ev.changes ?? null
    } else if (ev.type === 'clarification') {
      clarification.value = ev.clarification ?? null
      activity.value = '等待确认'
    } else if (ev.type === 'interrupt' && ev.interrupt) {
      pendingInterrupt.value = ev.interrupt
      pendingInterruptOpen.value = true
      activity.value = ev.interrupt.kind === 'plan_delete' ? '等待关闭方案确认'
        : ev.interrupt.kind === 'skill_publish' ? '等待绑定并发布 Skill'
        : ev.interrupt.kind === 'command_environment' ? '等待补充命令凭证' : '等待 Git 操作确认'
      flush()
    } else if (ev.type === 'error') {
      append(`\n[错误] ${ev.error}`)
    }
  }
  return { onEvent, flush, append, clearTemporary }
}

/**
 * 消费一条流并收尾；`msg` 是接帧的那条 assistant 消息。
 *
 * 帧的落点按会话号守着：中途切走会话就不再往这条消息里塞（它已经不在屏幕上了），
 * 也别去碰新会话的 loading —— 那是新会话自己的事。
 */
async function runStream(
  id: string,
  resp: Response,
  msg: Message,
  generation: number,
  signal?: AbortSignal,
) {
  const isCurrent = () =>
    generation === streamGeneration && currentId.value === id
  const { onEvent, flush, append, clearTemporary } = attachStream(msg, isCurrent)
  let completed = false
  let paused = false
  let failed = false
  let cancelled = false
  let persisted: Message | null = null
  try {
    completed = await consumeStream(
      id,
      resp,
      (ev) => {
        if (!isCurrent()) return
        if (ev.type === 'interrupt' && ev.interrupt) paused = true
        if (ev.type === 'error') failed = true
        if (ev.type === 'done') cancelled = ev.cancelled === true
        onEvent(ev)
      },
      signal,
    )
  } catch (e: any) {
    // 用户点的终止：AbortError 不是故障，那行「错误」不发，收尾标记在下面补
    if (isCurrent() && !paused && !stopping.value) append(`\n[错误] ${e.message ?? e}`)
  } finally {
    cancelled ||= isCurrent() && stopping.value && signal?.aborted === true
    const pausedForApproval = paused && !cancelled && !failed
    const ended = !pausedForApproval && (completed || cancelled || failed)
    if (cancelled) append(`\n\n${TERMINATED}`)
    if (ended) clearTemporary()
    else flush()
    // 暂停仍属于同一轮。只有确认结束或已读到最终记录才清理临时内容。
    if (isCurrent() && !pausedForApproval) {
      try {
        const record = msg.runId ? await getAssistantSnapshot(id, msg.runId) : undefined
        if (record && record.extra?.output_snapshot_status === 'final') {
          persisted = recordToMessage(record)
        }
      } catch {
        persisted = null
      }
    }
    if (persisted && isCurrent()) {
      clearTemporary()
      if (persisted.elapsedMs === undefined && msg.startedAt) {
        const endedAt = Date.parse(persisted.at)
        if (Number.isFinite(endedAt)) {
          persisted.elapsedMs = Math.max(0, endedAt - msg.startedAt)
        }
      }
      const at = messages.value.indexOf(msg)
      if (at >= 0) messages.value[at] = persisted
    } else if (!ended && !pausedForApproval && isCurrent()) {
      append('\n\n[连接在完成帧前中断，本轮可能仍在后台运行。请刷新页面接回。]')
      flush()
    }
    if (!persisted && ended) {
      msg.at = new Date().toISOString()
      // 计时收尾：从开跑那一刻算起，冻结下来（之后刷新回放也照实显示这个数）
      if (msg.startedAt) msg.elapsedMs = Date.now() - msg.startedAt
    }
    if (isCurrent()) {
      loading.value = false
      scrollToBottom(atBottom.value)
    }
    // 只清**自己**那份句柄与标记：切走会话后这条旧流的收尾不该去动新会话的状态
    // （清了的话，新会话那边点终止会被当成传输故障，正文后面多一行「错误」）
    if (streamAbort?.signal === signal) {
      stopping.value = false
      streamAbort = null
      streamSessionId = ''
    }
  }
}

/**
 * 这一次 409 是不是「本轮已在跑」？
 *
 * 409 有两种成因：本轮已在跑（把流接回来就行），以及会话已失效 / 缺仓库信息（接不回，
 * 只能报错）。两者状态码相同，唯一干净的判据是详情里那个 running 标志 ——
 * openSession 判断「刷新后要不要接回」用的也是它，这里不另立口径。
 */
async function runningExecutionId(id: string): Promise<string | null> {
  try {
    const detail = await getSession(id)
    return detail.running ? detail.execution_id ?? null : null
  } catch {
    return null
  }
}

/**
 * 快捷动作将预置请求填入输入框并发送，沿用会话的模型判定流程。
 */
function quickAct(text: string) {
  if (loading.value || !workspaceReady.value || !currentId.value) return
  input.value = text
  quickOpen.value = false
  void send()
}

async function sendTurn(choice?: { info: ClarificationInfo; answers: ClarificationAnswer[] }) {
  if (readOnlyChat.value) return
  const pickedLabels = choice
    ? clarificationAnswerLabels(choice.info, choice.answers.filter((answer) => answer.other === undefined))
    : []
  const text = choice ? '' : input.value.trim()
  const displayText = choice
    ? choice.answers.some((answer) => answer.other !== undefined)
      ? '已提交澄清回答'
      : `选择：${pickedLabels.join('；') || '澄清选项'}`
    : text
  if ((!choice && !text) || !currentId.value || loading.value) return
  // 工作区没好就不发（输入框此时也是禁用的，这里兜住其它触发路径）
  if (!workspaceReady.value) return
  const id = currentId.value

  // 先渲染、再去拿流：POST 的 await 要一直挂到后端把响应头发回来，等它回来才 push 的话，
  // 用户会以为没发出去而重发；而 loading 也还没置上、按钮尚未禁用，第二次点击真能发出去 ——
  // 后端那一轮已经在跑，于是收到 409。渲染与置 loading 都提前，这两个毛病一起消掉。
  clearComposerDraft(id)
  // 用户那条的时间＝发送时刻；AI 那条等流结束再补，与后端「回合收尾才写记录」对齐
  messages.value.push({ role: 'user', parts: [{ kind: 'text', content: displayText }], at: new Date().toISOString() })
  // 计时从这一下开始（用户口径：自己发的那轮就直接计时）
  messages.value.push({ role: 'assistant', parts: [], at: '', startedAt: Date.now() })
  // 取**数组里的响应式代理**来改（改局部原始对象不会触发重渲染）
  const msg = messages.value[messages.value.length - 1]
  loading.value = true
  activity.value = '正在思考'
  scrollToBottom()

  let resp: Response
  // 本轮的本地中断句柄：终止按钮拿它 abort（后端那一份由 cancelChat 负责）
  const controller = new AbortController()
  streamAbort = controller
  streamSessionId = id
  const generation = ++streamGeneration
  try {
    resp = await postChat(
      id,
      text,
      controller.signal,
      choice
        ? {
            clarificationId: choice.info.id,
            answers: choice.answers,
          }
        : undefined,
    )
  } catch (e: any) {
    if (streamAbort === controller) {
      streamAbort = null
      streamSessionId = ''
    }
    // 用户可能在 POST 返回前就切到了另一个会话。此时不能动当前页面的消息和输入框；
    // 只把失败内容还原到发起请求的那个会话草稿里。
    if (currentId.value !== id) {
      setComposerDraft(id, text)
      return
    }
    // 用户点的是终止（响应头还没回来就点了）：这不是发送失败 —— 别摘掉刚放上去的两条消息、
    // 也别弹窗。那一条用户消息后端大概率已经收下（刷新后历史上看得到），本地这轮就停在
    // 这里：AI 那条只留终止标记，跟库里那条记录对得上。
    if (stopping.value) {
      stopping.value = false
      loading.value = false
      msg.parts.push({ kind: 'text', content: TERMINATED })
      msg.at = new Date().toISOString()
      if (msg.startedAt) msg.elapsedMs = Date.now() - msg.startedAt
      return
    }
    // 没发出去：把刚放上去的两条摘掉、输入还原，别留下两条空消息（用户那条后端根本没收到）。
    // loading 期间输入框与按钮都是禁用的，末尾这两条不会被别人动过，按下标摘是安全的。
    messages.value.splice(messages.value.length - 2, 2)
    if (choice) clarification.value = choice.info
    else setComposerDraft(id, text)
    loading.value = false
    // 409 的两种成因状态码相同，靠 running 区分（见 runningExecutionId）：本轮真在跑就接回它，
    // 用户那条后端没收到，所以内容留在输入框里，等这一轮完了他自己再发一次；
    // 会话已失效 / 缺仓库信息则接不回，只能把服务端那句报出来。
    const executionId = await runningExecutionId(id)
    if (currentId.value !== id) return
    if (executionId) {
      await attachRunning(id, executionId)
      return
    }
    alert(e.message ?? '发送失败')
    return
  }
  if (currentId.value !== id || generation !== streamGeneration) return
  msg.runId = resp.headers.get('X-Run-ID') ?? undefined
  await runStream(id, resp, msg, generation, controller.signal)
}

async function send() {
  await sendTurn()
}

async function submitCredentialRequest(mode: CredentialMode, values: Record<string, string>) {
  await submitInterrupt({ mode, values })
}

async function submitInterrupt(body: InterruptResponse) {
  const info = pendingInterrupt.value
  if (!info || pendingInterruptBusy.value || !currentId.value) return
  pendingInterruptBusy.value = true
  try {
    const id = currentId.value
    const resumed = await resumeInterrupt(id, info.interrupt_id, body)
    if (currentId.value !== id) return
    pendingInterrupt.value = null
    pendingInterruptOpen.value = false
    abortCurrentStream()
    await attachRunning(id, resumed.execution_id, resumed.run_id)
  } catch (e: any) {
    if (e instanceof InterruptExpiredError && pendingInterrupt.value === info) {
      expiredInterrupt.value = info.interrupt_id
      pendingInterruptOpen.value = false
      setNotice(e.message)
    } else {
      setNotice(`提交确认失败：${e?.message ?? e}`)
    }
  } finally {
    pendingInterruptBusy.value = false
  }
}

function submitClarification(answers: ClarificationAnswer[]) {
  const info = clarification.value
  if (!info || clarificationBusy.value) return
  const expected = clarificationSteps(info).length
  if (!expected || answers.length !== expected) return
  clarification.value = null
  clarificationBusy.value = true
  void sendTurn({ info, answers }).finally(() => {
    clarificationBusy.value = false
  })
}

/**
 * 终止正在跑的这一轮。
 *
 * 两件事都得做，缺一不可：`cancelChat` 让后端把那一轮的 task 取消掉（只断本地连接是没用的
 * —— 按后端的约定，请求断了断的只是订阅，运行照跑）。后端确认取消后再断开本地流，
 * 请求失败时继续接收该轮的事件。
 */
async function stopRun() {
  const id = currentId.value
  if (!id || !loading.value || stopping.value) return
  stopping.value = true
  activity.value = '正在终止'
  const controller = streamAbort
  try {
    if (await cancelChat(id) && streamAbort === controller) controller?.abort()
  } catch {
    setNotice('终止请求没能送达后端，那一轮可能仍在运行')
  } finally {
    if (streamAbort === controller && !controller?.signal.aborted) stopping.value = false
  }
}

/** 首次订阅、刷新和审批恢复都按逻辑轮次绑定消息，执行 ID 只选择输出流。 */
async function attachRunning(id: string, executionId: string, expectedRunId?: string | null) {
  if (streamAbort && streamSessionId === id && !streamAbort.signal.aborted) return
  if (streamAbort) abortCurrentStream()
  // 接回来的流同样可终止：刷新断的只是订阅，后端那一轮还在跑
  const controller = new AbortController()
  streamAbort = controller
  streamSessionId = id
  const generation = ++streamGeneration
  loading.value = true
  activity.value = '正在接续本轮'
  const current = () => currentId.value === id && generation === streamGeneration && streamAbort === controller
  let runId = expectedRunId
  try {
    const resp = await subscribeExecution(id, executionId, 0, controller.signal)
    if (!current()) return
    runId = resp.headers.get('X-Run-ID') ?? expectedRunId
    if (!runId || (expectedRunId && runId !== expectedRunId)) {
      controller.abort()
      setNotice('无法确认消息所属轮次，请刷新会话。')
      return
    }
    // 该轮可能早于当前历史分页，也可能尚未写入首个快照。
    const snapshot = assistantForRun(messages.value, runId)
      ? undefined
      : await getAssistantSnapshot(id, runId).catch(() => undefined)
    if (!current()) return
    const msg = ensureAssistant<Message>(messages.value, runId, () =>
      (snapshot && recordToMessage(snapshot)) ?? { role: 'assistant', parts: [], at: '' },
    )
    const lastUser = [...messages.value].reverse().find((item) => item.role === 'user')
    const startedAt = lastUser ? Date.parse(lastUser.at) : NaN
    msg.startedAt ??= Number.isFinite(startedAt) ? startedAt : Date.now()
    msg.at = ''
    msg.elapsedMs = undefined
    scrollToBottom()
    await runStream(id, resp, msg, generation, controller.signal)
  } catch {
    // 订阅之前流可能已过期，仍可按同一轮次读取数据库中的最终结果。
    if (!current() || !runId) return
    const snapshot = await getAssistantSnapshot(id, runId).catch(() => undefined)
    if (!current()) return
    const saved = snapshot && recordToMessage(snapshot)
    if (saved) {
      const existing = assistantForRun(messages.value, runId)
      if (existing) messages.value[messages.value.indexOf(existing)] = saved
      else messages.value.push(saved)
    }
    if (snapshot?.extra?.output_snapshot_status !== 'final') setNotice('暂时无法接回本轮，请刷新会话。')
  } finally {
    if (current()) {
      streamAbort = null
      streamSessionId = ''
      loading.value = false
      activity.value = ''
    }
  }
}

// 初次加载：先拉会话列表，再恢复上次的页面（见 restoreLastView）
setUnauthorizedHandler(() => {
  abortCurrentStream()
  authUser.value = null
  authReady.value = true
  sessionRename.value = null
  messages.value = []
  sessions.value = []
  currentId.value = ''
  composerDrafts.value = {}
})

onMounted(() => {
  void bootstrapAuth()
  window.addEventListener('click', closeAccountMenu)
  window.addEventListener('keydown', onAccountMenuKeydown)
})
// 手改地址 / 前进后退改了 hash：跟着切页（页面自己写 hash 那几次不会触发这里）
const unwatchView = watchView((next) => {
  view.value = next.view
  settingsPanel.value = next.panel
})

// 「working… 12s」那个秒针：只在有活在跑时开，跑完就停（空转的定时器没必要留着）
let tickTimer = 0
watch(loading, (on) => {
  if (on && !tickTimer) {
    nowTick.value = Date.now()
    tickTimer = window.setInterval(() => {
      nowTick.value = Date.now()
    }, 1000)
  } else if (!on && tickTimer) {
    clearInterval(tickTimer)
    tickTimer = 0
  }
})

onUnmounted(() => {
  // 卸载时停掉轮询：定时器持有组件闭包，不停会在切页后继续打接口
  abortCurrentStream()
  stopWorkspacePoll()
  if (tickTimer) clearInterval(tickTimer)
  unwatchView()
  window.removeEventListener('click', closeAccountMenu)
  window.removeEventListener('keydown', onAccountMenuKeydown)
  setUnauthorizedHandler(null)
})
</script>

<template>
  <div v-if="!authReady" class="auth-page">
    <section class="auth-card"><p class="auth-note">正在检查登录状态…</p></section>
  </div>
  <LoginPage v-else-if="!authUser" @authenticated="enterWorkspace" />
  <PasswordChangeGate
    v-else-if="authUser.must_change_password"
    :user="authUser"
    @changed="passwordChanged"
    @logout="leaveWorkspace"
  />
  <div v-else class="app">
    <!-- 左侧会话栏：可收起（收成一条竖标签）、可拖宽 -->
    <aside
      class="sidebar"
      v-show="view === 'chat'"
      :class="{ collapsed: sidebarCollapsed }"
      :style="sidebarCollapsed ? null : { width: `${sidebarWidth}px` }"
    >
      <div v-if="sidebarCollapsed" class="rail">
        <!-- 收起态的展开按钮放在最上面：与右侧栏同款、同位置，一眼能找到 -->
        <button class="panel-toggle-btn" title="展开会话栏" @click="toggleSidebar">›</button>
        <button class="rail-tab" title="展开会话栏" @click="toggleSidebar">会话</button>
        <button class="rail-icon" title="新对话" @click="startNewChat">＋</button>
        <div class="rail-footer">
          <button class="rail-icon" title="设置" aria-label="设置" @click="view = 'settings'">
            <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
              <path d="M2.5 5h11M2.5 11h11" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
              <circle cx="6" cy="5" r="1.9" fill="var(--surface)" stroke="currentColor" stroke-width="1.4" />
              <circle cx="10.5" cy="11" r="1.9" fill="var(--surface)" stroke="currentColor" stroke-width="1.4" />
            </svg>
          </button>
          <button
            class="rail-user"
            title="账号详情"
            :aria-label="`账号详情 ${authUser.username}`"
            @click.stop="openAccountDetails(true)"
          >
            {{ (authUser.display_name || authUser.username).slice(0, 1) }}
          </button>
        </div>
      </div>

      <div v-else class="sidebar-body">
        <div class="brand-row">
          <div class="brand">ai-coding-harness</div>
          <button class="panel-toggle-btn" title="收起会话栏" @click="toggleSidebar">‹</button>
        </div>
        <button class="new-chat" @click="startNewChat">＋ 新对话</button>
        <button
          v-if="authUser.role === 'admin'"
          class="new-chat"
          type="button"
          :aria-pressed="showAllSessions"
          @click="toggleAllSessions"
        >
          {{ showAllSessions ? '切回我的会话' : '查看全部会话' }}
        </button>
        <div class="session-list">
          <div
            v-for="s in sessions"
            :key="s.session_id"
            class="session-item"
            :class="{ active: s.session_id === currentId }"
            @click="openSession(s.session_id)"
          >
            <div class="session-main">
              <form
                v-if="sessionRename?.sessionId === s.session_id"
                class="session-rename"
                @click.stop
                @submit.prevent="saveSessionRename"
                @keydown.esc.stop.prevent="cancelSessionRename"
              >
                <div class="session-rename-controls">
                  <input
                    ref="sessionTitleInputs"
                    v-model="sessionRename.title"
                    aria-label="会话名称"
                    :aria-invalid="Boolean(sessionRename.error)"
                    :disabled="sessionRename.saving"
                    autocomplete="off"
                    spellcheck="false"
                    @input="sessionRename.error = ''"
                  />
                  <button class="session-btn" type="submit" title="保存" aria-label="保存会话名称" :disabled="sessionRename.saving">✓</button>
                  <button class="session-btn" type="button" title="取消" aria-label="取消改名" :disabled="sessionRename.saving" @click="cancelSessionRename">×</button>
                </div>
                <span v-if="sessionRename.error" class="session-rename-error" role="alert">{{ sessionRename.error }}</span>
              </form>
              <span v-else class="session-title">{{ sessionTitle(s) }}<template v-if="showAllSessions && s.read_only && s.user_id"> · 用户 {{ s.user_id }}</template></span>
              <span class="session-repo" :title="s.repositories.map(repo => repo.url).join('\n')">
                {{ s.repositories.map(repo => repo.full_name).join(' · ') || '无仓库' }}
              </span>
            </div>
            <span v-if="s.status === 'archived'" class="session-archive-label">已归档</span>
            <button
              v-if="s.session_id === currentId && s.status === 'active' && !s.read_only && sessionRename?.sessionId !== s.session_id"
              class="session-btn session-repository-btn"
              type="button" title="添加仓库" aria-label="添加仓库"
              @click.stop="openRepositoryDialog(s.session_id)"
            >
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                <path d="M11 20H6a2 2 0 0 1 0-4h5M6 16V5a2 2 0 0 1 2-2h9v8M17 14v8m-4-4h8"
                  stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" />
              </svg>
            </button>
            <button
              v-if="s.status === 'active' && !s.read_only && sessionRename?.sessionId !== s.session_id"
              class="session-btn session-rename-btn"
              type="button"
              title="重命名会话"
              aria-label="重命名会话"
              :disabled="Boolean(sessionRename?.saving)"
              @click.stop="startSessionRename(s)"
            >
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                <path
                  d="m14 6 4 4m-13 9 4.5-1 10-10a2.8 2.8 0 0 0-4-4l-10 10L5 19Z"
                  stroke="currentColor"
                  stroke-width="1.7"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                />
              </svg>
            </button>
            <button
              v-if="s.status === 'active' && !s.read_only && sessionRename?.sessionId !== s.session_id"
              class="session-btn session-archive-btn"
              type="button"
              :title="archivingId === s.session_id ? '归档中…' : '归档'"
              :aria-label="archivingId === s.session_id ? '归档中' : '归档'"
              :disabled="Boolean(archivingId) || (currentId === s.session_id && loading)"
              @click.stop="archiveSession(s.session_id)"
            >
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                <path
                  d="M3 5h18v4H3zM5 9v11h14V9m-9 4h4"
                  stroke="currentColor"
                  stroke-width="1.7"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                />
              </svg>
            </button>
            <button v-if="s.status !== 'archived' && !s.read_only && sessionRename?.sessionId !== s.session_id" class="session-btn session-del" title="删除" @click.stop="removeSession(s.session_id)">
              ×
            </button>
          </div>
        </div>
        <div class="sidebar-footer">
          <button
            class="account-chip"
            type="button"
            title="账号详情"
            @click.stop="toggleAccountDetails"
          >
            {{ authUser.username }}
          </button>
          <button class="sidebar-settings" type="button" title="设置" aria-label="设置" @click="view = 'settings'">
            <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
              <path d="M2.5 5h11M2.5 11h11" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
              <circle cx="6" cy="5" r="1.9" fill="var(--surface)" stroke="currentColor" stroke-width="1.4" />
              <circle cx="10.5" cy="11" r="1.9" fill="var(--surface)" stroke="currentColor" stroke-width="1.4" />
            </svg>
          </button>
          <div v-if="accountOpen" class="account-popover" @click.stop>
            <div class="account-popover-head">
              <span class="account-avatar">{{ (authUser.display_name || authUser.username).slice(0, 1) }}</span>
              <div>
                <strong>{{ authUser.display_name }}</strong>
                <span>{{ authUser.username }}</span>
              </div>
              <span class="user-badge" :class="authUser.role">{{ accountRoleLabel(authUser.role) }}</span>
            </div>

            <p v-if="accountLoading" class="account-note">正在读取账号详情…</p>
            <p v-else-if="accountError" class="account-note error">{{ accountError }}</p>
            <dl v-else-if="accountProfile" class="account-details">
              <dt>用户 ID</dt><dd>{{ accountProfile.id }}</dd>
              <dt>账号创建</dt><dd>{{ accountDate(accountProfile.created_at) }}</dd>
              <dt>最近活动</dt><dd>{{ accountDate(accountProfile.last_active_at) }}</dd>
              <dt>活跃会话</dt><dd>{{ accountProfile.active_sessions }}</dd>
              <dt>当前登录</dt><dd>{{ accountDate(accountProfile.current_session_started_at) }}</dd>
              <dt>会话到期</dt><dd>{{ accountDate(accountProfile.current_session_expires_at) }}</dd>
            </dl>

            <div class="account-actions">
              <button
                class="btn btn-small"
                type="button"
                @click="settingsPanel = 'basic'; view = 'settings'; closeAccountMenu()"
              >
                修改密码
              </button>
              <button class="btn btn-small account-logout" type="button" @click="leaveWorkspace">
                退出登录
              </button>
            </div>
          </div>
        </div>
      </div>
    </aside>

    <!-- 左侧拖拽热区：拖动改宽、双击回到默认、方向键微调 -->
    <div
      v-if="!sidebarCollapsed && view === 'chat'"
      class="grip"
      role="separator"
      aria-orientation="vertical"
      :aria-valuemin="sidebarMin"
      :aria-valuemax="sidebarMax"
      :aria-valuenow="sidebarWidth"
      aria-label="调整会话栏宽度"
      tabindex="0"
      @pointerdown="sidebarGripDown"
      @pointermove="sidebarGripMove"
      @pointerup="sidebarGripUp"
      @pointercancel="sidebarGripUp"
      @dblclick="resetSidebarWidth"
      @keydown="sidebarGripKey"
    ></div>

    <main v-show="view === 'chat'" class="main">
      <div v-if="viewingArchive" class="workspace-bar session-archive-bar">
        <span>已归档 · 只读</span>
        <button v-if="!viewingOtherUser" type="button" class="ws-retry" @click="openBranchDialog()">
          创建分支会话
        </button>
        <a class="ws-retry" :href="archiveDownloadUrl(currentId)">下载 ZIP</a>
      </div>
      <div v-else-if="viewingOtherUser" class="workspace-bar">管理员只读查看</div>
      <!-- 新建对话：选择已登记仓库 -->
      <div v-if="pendingRepo" class="repo-setup">
        <h2>新建对话</h2>
        <p v-if="catalogLoading" class="hint">正在加载仓库…</p>
        <p v-else-if="catalogError" class="hint" role="alert">{{ catalogError }}</p>
        <button v-else-if="!registeredRepositories.length" type="button" class="btn"
          @click="openRepositorySettings">前往设置添加仓库</button>
        <template v-else>
        <div v-for="(repository, index) in newRepositories" :key="index" class="new-repository-row">
          <RepositoryPicker v-model="repository.repository_id" :label="'仓库 ' + (index + 1)"
            :repositories="registeredRepositories" :disabled="loading || catalogLoading || !!catalogError"
            :used-ids="newRepositories.filter((_, i) => i !== index).map((repo) => repo.repository_id)" />
          <button v-if="newRepositories.length > 1" type="button" class="btn" :disabled="loading" :aria-label="'移除仓库 ' + (index + 1)"
            @click="newRepositories.splice(index, 1)">移除</button>
        </div>
        </template>
        <button type="button" class="btn" :disabled="loading || catalogLoading || !!catalogError || newRepositories.length >= 21 ||
            newRepositories.length >= registeredRepositories.length"
          @click="newRepositories.push({ repository_id: 0 })">＋ 添加仓库</button>
        <button class="primary" :disabled="loading || catalogLoading || !!catalogError || newRepositories.some((repo) => !repo.repository_id)" @click="confirmNewChat">
          开始
        </button>
      </div>

      <!-- 空状态 -->
      <div v-else-if="!messages.length" class="welcome">
        <h1>{{ viewingArchive ? '没有可显示的消息' : '有什么可以帮你的？' }}</h1>
        <p v-if="!viewingArchive" class="hint">选中或新建一个对话，然后输入消息</p>
        <button v-else-if="hasMoreHistory" class="btn" type="button" @click="showEarlier">加载更早的记录</button>
      </div>

      <!-- 消息区：外面这层只做「回到最新」的定位锚点，不参与滚动 -->
      <div v-else class="messages-wrap">
      <div class="messages" ref="msgBox" @scroll.passive="onMessagesScroll" @click="onMessagesClick">
        <!-- 更早的历史先不挂进 DOM（见 visibleTail）：真要翻再点出来 -->
        <div v-if="loadingOlder" class="load-earlier">正在加载更早的历史…</div>
        <div v-else-if="hasMoreHistory" class="load-earlier">
          <button type="button" @click="showEarlier">加载更早的 20 条</button>
        </div>
        <!-- key 与待办折叠 key 一律用**绝对**下标（hiddenCount + i）：窗口往前滑时下标不能跟着变，
             否则同一个下标会落到另一条消息上，折叠状态会串 -->
        <div v-for="(m, i) in visibleMessages" :key="hiddenCount + i" class="msg" :class="m.role">
          <!-- 用户输入按纯文本显示；AI 回复按块渲染：正文 Markdown，待办是列表 -->
          <div v-if="m.role === 'user'" class="bubble">{{ userText(m) }}</div>
          <div v-else class="bubble">
            <!-- 执行时间（用户口径：放在 AI 回复的最上面，就叫 working…）。
                 跑着显示 `working… 12s`，跑完冻结成「用时 12s」。 -->
            <p v-if="m.startedAt || m.elapsedMs !== undefined" class="working">
              <template v-if="m.elapsedMs !== undefined">用时 {{ elapsedLabel(m) }}</template>
              <template v-else>working<span class="working-dots">…</span> {{ elapsedLabel(m) }}</template>
            </p>
            <HandoffRun
              v-for="(run, ri) in handoffParts(m)"
              :key="`${ri}:${run.root_id}`"
              :node="run.root"
              :tree="run"
            />
            <template v-for="(entry, ei) in flowEntries(m)"
              :key="entry.kind === 'reasoning' ? `reasoning:${entry.id}` : `${entry.kind}:${ei}`">
              <ReasoningBlock
                v-if="entry.kind === 'reasoning'"
                :label="reasoningAgentLabel(entry.agent)"
                :text="entry.content"
              />
              <div v-else-if="entry.kind === 'progress_text'" class="ai-part text streaming-text">
                {{ entry.content }}
              </div>
              <div
                v-else
                class="ai-part text"
                :class="m.at ? 'markdown' : 'streaming-text'"
              >
                <!-- v-memo：任务结束后正文不再变，整组只 parse 一次。 -->
                <MarkdownContent
                  v-if="m.at"
                  v-memo="[groupText(entry.parts)]"
                  :source="groupText(entry.parts)"
                />
                <div v-else class="streaming-plain">{{ groupText(entry.parts) }}</div>
              </div>
            </template>
            <ReviewCard
              v-for="(review, ri) in reviewParts(m)"
              :key="`review:${review.review_id}:${ri}`"
              :review="review"
              :read-only="readOnlyChat"
              @create-pr="requestCreatePr"
            />
            <!-- 待办树固定画在正文下面：它表示「现在什么状态」，不是「说到哪儿了」。
                 整棵全完成、且这一轮已收尾就不画（见 showsTodos）—— 那份全绿清单只是噪音，
                 没做完才要留着；空列表是「参数还没流完」的中间态，也不占位 -->
            <!-- 方案：以一条链接出现，点开就地展开步骤与全文。原来它只活在右侧「计划」
                 面板里，面板取消后改由聊天流承载（落库记录 + 实时帧同一形状）。 -->
            <div v-if="planPart(m)" class="ai-part plan-link">
              <button class="plan-head" :aria-expanded="isPlanOpen(planPart(m)!.plan_id)" @click="togglePlan(planPart(m)!.plan_id)">
                <span class="plan-icon">📋</span>
                <span class="plan-anchor">方案：{{ planTitle(m) }}</span>
                <span class="plan-badge" :class="planStatus(m)">{{ planLabel(planStatus(m)) }}</span>
                <span v-if="planProgress(m)" class="plan-progress">{{ planProgress(m) }}</span>
                <span class="plan-caret" :class="{ open: isPlanOpen(planPart(m)!.plan_id) }"></span>
              </button>
              <div v-if="isPlanOpen(planPart(m)!.plan_id)" class="plan-body">
                <ol v-if="planSteps(m).length" class="plan-steps">
                  <li v-for="s in planSteps(m)" :key="s.index" class="plan-step" :class="s.status">
                    <div class="step-row" :title="s.goal || ''" @click="toggleStep(s.index)">
                      <span class="step-dot" :class="s.status"></span>
                      <span class="step-index">{{ s.index }}</span>
                      <span class="step-goal">{{ s.goal }}</span>
                      <span class="step-caret" :class="{ open: expandedSteps.includes(s.index) }">›</span>
                    </div>
                    <div v-if="expandedSteps.includes(s.index)" class="step-detail">
                      <!-- 列表里 goal 被截成一行，点开才给全 —— 旧格式（goal 写得长）也能读全 -->
                      <div class="step-field">
                        <span class="detail-label">目标</span>
                        <span class="step-criteria">{{ s.goal }}</span>
                      </div>
                      <div class="step-field">
                        <span class="detail-label">状态</span>
                        <span class="step-status" :class="s.status">{{ stepLabel(s.status) }}</span>
                      </div>
                      <div v-if="s.files && s.files.length" class="step-field">
                        <span class="detail-label">涉及文件</span>
                        <span class="step-files">
                          <!-- 点一下就跳到代码面板并打开这个文件（不切走当前对话） -->
                          <button
                            v-for="(f, i) in s.files"
                            :key="i"
                            class="step-file"
                            :title="`在代码面板打开 ${f}`"
                            @click="openCodeFile(f)"
                          >
                            {{ f }}
                          </button>
                        </span>
                      </div>
                      <div v-if="s.done_criteria" class="step-field">
                        <span class="detail-label">完成标准</span>
                        <span class="step-criteria">{{ s.done_criteria }}</span>
                      </div>
                      <div v-if="!s.files?.length && !s.done_criteria" class="step-field muted">
                        该步未填写涉及文件与完成标准
                      </div>
                    </div>
                  </li>
                </ol>
                <p v-else class="plan-empty">该方案没有结构化步骤</p>
                <!-- 方案全文（Markdown）：步骤是索引，正文才是细节 -->
                <MarkdownContent
                  v-if="planMarkdown(m)"
                  v-memo="[planMarkdown(m)]"
                  class="plan-content"
                  :source="planMarkdown(m)"
                />
              </div>
            </div>
            <ul v-if="showsTodos(m)" class="ai-part todos">
              <li v-for="(t, k) in todosPart(m)" :key="k" :class="statusClass(t.status)">
                <div class="todo-row">
                  <span class="todo-mark"></span>
                  <span class="todo-text">{{ t.content }}</span>
                  <button
                    v-if="t.children?.length"
                    class="todo-toggle"
                    :aria-expanded="isTodoOpen(m, k, hiddenCount + i)"
                    @click.stop="toggleTodo(m, k, hiddenCount + i)"
                  >
                    {{ doneCount(t) }}
                    <span class="todo-caret" :class="{ open: isTodoOpen(m, k, hiddenCount + i) }"></span>
                  </button>
                </div>
                <!-- 子任务：子智能体自己那份 write_todos -->
                <ul v-if="t.children?.length && isTodoOpen(m, k, hiddenCount + i)" class="todo-children">
                  <li v-for="(c, n) in t.children" :key="n" :class="statusClass(c.status)">
                    <span class="todo-mark"></span>
                    <span class="todo-text">{{ c.content }}</span>
                  </li>
                </ul>
              </li>
            </ul>
            <!-- 还没出任何块（正在思考）：留个占位，别让气泡空成一片 -->
            <!-- v-memo="[]"：正文是常量，渲染一次就够（等价 v-once），别让它跟着每一帧重跑 -->
            <div
              v-if="!m.parts.length"
              v-memo="[]"
              class="ai-part text markdown"
              v-html="renderMarkdown('…')"
            ></div>
          </div>
          <!-- 本轮消耗：贴在时间那一行上面。默认显示（藏起来等于没做），可在右栏关掉。
               展开态用**绝对**下标（hiddenCount + i）—— 窗口往前滑时下标不能跟着变 -->
          <div
            v-if="m.changes && !readOnlyChat"
            class="msg-changes"
            :class="{ open: changesPage === m.changes }"
          >
            <button
              class="msg-changes-badge"
              :title="changesPage === m.changes ? '收起改动' : '在右侧查看本轮改动'"
              @click="openChanges(m.changes)"
            >
              <span class="msg-changes-dot"></span>
              {{ changesSummary(m.changes) }}
            </button>
          </div>
          <div
            v-if="showUsage && m.role === 'assistant' && m.usage"
            class="msg-usage"
            :class="{ open: usageOpen[hiddenCount + i] }"
          >
            <button
              class="msg-usage-badge"
              :title="usageOpen[hiddenCount + i] ? '收起明细' : '展开明细'"
              @click="toggleUsage(hiddenCount + i)"
            >
              <span class="msg-usage-dot"></span>
              {{ usageSummary(m.usage) }}
              <span v-if="m.usage.interrupted" class="msg-usage-flag">（中断）</span>
              <span v-if="m.usage.missing" class="msg-usage-flag">
                {{ m.usage.missing }} 次无用量
              </span>
            </button>
            <ul v-if="usageOpen[hiddenCount + i]" class="msg-usage-detail">
              <li v-for="row in usageRows(m.usage)" :key="row.actor">
                <b>{{ row.label }}</b>
                <span>{{ row.summary }}</span>
              </li>
            </ul>
          </div>
          <!-- 末行：**回答这条的模型** + 时间（两者都没有就整块不渲染，不占位）。
               模型不受「显示用量」开关影响 —— 它是「谁答的」，不是账。 -->
          <div v-if="m.usage?.model || formatMessageTime(m.at)" class="msg-time">
            <template v-if="m.usage?.model">
              <span class="msg-model" :title="`本轮主控模型：${m.usage.model}`">
                {{ m.usage.model }}
              </span>
              <span v-if="formatMessageTime(m.at)" class="msg-meta-sep">·</span>
            </template>
            {{ formatMessageTime(m.at) }}
            <button
              v-if="canCopyReply(m)"
              type="button"
              class="msg-copy"
              title="复制回复"
              aria-label="复制回复"
              @click.stop="copyReply(m)"
            >
              <svg
                width="16" height="16" viewBox="0 0 16 16" fill="none"
                stroke="currentColor" stroke-width="1.4" stroke-linecap="round"
                stroke-linejoin="round" aria-hidden="true"
              >
                <template v-if="replyCopyFeedback?.message === m">
                  <path v-if="replyCopyFeedback.copied" d="m3.5 8 3 3 6-6" />
                  <template v-else>
                    <circle cx="8" cy="8" r="6" />
                    <path d="M8 5v3.5m0 2.5h.01" />
                  </template>
                </template>
                <template v-else>
                  <rect x="5.5" y="5.5" width="8.5" height="8.5" rx="1.5" />
                  <path d="M10.5 5.5v-2A1.5 1.5 0 0 0 9 2H3.5A1.5 1.5 0 0 0 2 3.5V9a1.5 1.5 0 0 0 1.5 1.5h2" />
                </template>
              </svg>
            </button>
            <button v-if="m.recordId && canCopyReply(m) && !viewingOtherUser" type="button"
              class="msg-copy" title="从此处创建分支会话" aria-label="从此处创建分支会话"
              @click.stop="openBranchDialog(m.recordId)">
              <svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor"
                stroke-width="1.4" stroke-linecap="round" aria-hidden="true">
                <path d="M4 5v6m0-2h4a3 3 0 0 0 3-3V5" />
                <circle cx="4" cy="3.5" r="1.5" /><circle cx="4" cy="12.5" r="1.5" />
                <circle cx="11" cy="3.5" r="1.5" />
              </svg>
            </button>
          </div>
        </div>
        <span class="msg-copy-status" role="status">
          {{ replyCopyFeedback ? (replyCopyFeedback.copied ? '已复制' : '复制失败') : '' }}
        </span>
        <!-- 流式进行中的提示：请求没结束就一直转，结束时连同 loading 一起消失 -->
        <div v-if="loading" class="thinking">
          <span class="thinking-dots"><i></i><i></i><i></i></span>
          <span class="thinking-text">{{ activity }}</span>
        </div>
      </div>
      <!-- 翻上去之后浮出来：圆形钮，点击平滑回到底部 -->
      <button
        v-if="!atBottom"
        type="button"
        class="jump-latest"
        title="回到最新"
        aria-label="回到最新"
        @click="jumpToLatest"
      >
        <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
          <path
            d="M12 4v14m0 0 6-6m-6 6-6-6"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
          />
        </svg>
      </button>
      </div>

      <!-- 一次性提示（如复用既有会话）：几秒后自己消失，不用点 -->
      <div v-if="notice" class="notice-bar">{{ notice }}</div>

      <!-- 代码工作区状态条：非就绪时占位，就绪后整条消失 -->
      <div
        v-if="!readOnlyChat && !pendingRepo && currentId && !workspaceReady"
        class="workspace-bar"
        :class="workspaceStatus"
      >
        <template v-if="workspacePreparing">
          <span class="thinking-dots"><i></i><i></i><i></i></span>
          <span>代码工作区准备中…</span>
        </template>
        <template v-else>
          <span>代码工作区创建异常，请重试</span>
          <button class="ws-retry" :disabled="workspaceBusy" @click="retryWorkspace">重试</button>
        </template>
      </div>

      <!-- 输入区 -->
      <!-- 快捷动作：只留两个**无参数、点了就该发生**的。默认收起 —— 常驻一行会占掉
           输入的注意力，需要时点一下展开。动作就是替你发一句话（命中关键字层那一关，
           判定确定，不依赖分类模型）。 -->
      <div v-if="!readOnlyChat && !pendingRepo && currentId" class="quickbar">
        <button
          class="quick-toggle"
          :aria-expanded="quickOpen"
          :disabled="loading || !!pendingInterrupt || !workspaceReady"
          @click="quickOpen = !quickOpen"
        >
          快捷 {{ quickOpen ? '▾' : '▸' }}
        </button>
        <template v-if="quickOpen">
          <button class="quick-act" :disabled="loading || !!pendingInterrupt || !workspaceReady" @click="quickAct('刷新仓库记忆')">
            刷新仓库记忆
          </button>
          <button class="quick-act" :disabled="loading || !!pendingInterrupt || !workspaceReady" @click="quickAct('同步仓库')">
            同步代码
          </button>
        </template>
      </div>
      <!-- 输入区 -->
      <div v-if="!readOnlyChat && !pendingRepo" class="composer">
        <button
          v-if="pendingInterrupt && !pendingInterruptOpen"
          class="git-approval-reopen"
          type="button"
          :disabled="expiredInterrupt === pendingInterrupt.interrupt_id"
          @click="pendingInterruptOpen = true"
        >
          {{ expiredInterrupt === pendingInterrupt.interrupt_id ? '中断已过期，正在同步本轮状态…'
            : pendingInterrupt.kind === 'plan_delete' ? '方案待关闭 · 打开确认'
            : pendingInterrupt.kind === 'skill_publish' ? 'Skill 待发布 · 选择角色'
            : pendingInterrupt.kind === 'command_environment'
              ? '命令凭证待填写 · 打开表单'
              : '有待确认的 Git 操作 · 打开审批' }}
        </button>
        <textarea
          v-model="input"
          ref="composerInput"
          class="composer-input"
          rows="1"
          placeholder="给 ai-coding-harness 发送消息…"
          aria-describedby="composer-credential-hint"
          :disabled="!currentId || loading || !!pendingInterrupt || !workspaceReady"
          @compositionstart="composerComposing = true"
          @compositionend="composerComposing = false"
          @keydown.enter.exact="onComposerEnter"
        />
        <!-- 正在跑时这一格换成「终止」：停的是本轮，会话与已产出的内容都留着 -->
        <button
          v-if="loading"
          class="primary send stop"
          :disabled="stopping"
          title="终止本轮（已产出的内容会留在历史里）"
          @click="stopRun"
        >
          终止
        </button>
        <button
          v-else
          class="primary send"
          :disabled="!input.trim() || !currentId || !workspaceReady"
          @click="send"
        >
          发送
        </button>
        <div
          v-if="currentId && latestContext"
          class="ctx-ring"
          :class="contextLevel"
          tabindex="0"
          :aria-label="`主 Agent 上下文已用 ${contextPercent}%`"
          aria-describedby="composer-context-tooltip"
        >
          <svg viewBox="0 0 36 36" width="30" height="30" aria-hidden="true">
            <circle class="ctx-ring-track" cx="18" cy="18" r="15.5" />
            <circle
              class="ctx-ring-fill"
              cx="18"
              cy="18"
              r="15.5"
              pathLength="100"
              :stroke-dasharray="`${contextPercent} ${100 - contextPercent}`"
            />
          </svg>
          <span class="ctx-ring-num" aria-hidden="true">{{ contextPercent }}</span>
          <div id="composer-context-tooltip" class="ctx-tooltip" role="tooltip">
            <div class="ctx-tooltip-row">
              <span>主 Agent</span>
              <span>{{ formatContextTokens(latestContext.input ?? latestContext.max_input ?? 0, latestContext.window) }}</span>
              <strong>{{ contextPercent }}%</strong>
            </div>
            <div v-if="latestDelegateContext" class="ctx-tooltip-row">
              <span class="ctx-tooltip-role">{{ latestDelegateContext.role }}</span>
              <span>{{ formatContextTokens(latestDelegateContext.input, latestDelegateContext.window) }}</span>
              <strong>{{ Math.min(100, Math.round(latestDelegateContext.ratio * 100)) }}%</strong>
            </div>
            <p v-if="contextLevel === 'alert' || latestContext.compressed" class="ctx-tooltip-note">
              <span v-if="contextLevel === 'alert'">主 Agent 上下文使用率较高。</span>
              <span v-if="latestContext.compressed">主 Agent 已压缩 {{ latestContext.compressed }} 次。</span>
            </p>
          </div>
        </div>
        <p id="composer-credential-hint" class="composer-credential-hint">{{ CREDENTIAL_INPUT_NOTICE }}</p>
      </div>
    </main>

    <!-- 右侧拖拽热区（收起了就没有可拖的宽度，热区一并隐藏） -->
    <div
      v-if="currentId && !readOnlyChat && !pendingRepo && !panelCollapsed && !panelFullscreen && view === 'chat'"
      class="grip"
      role="separator"
      aria-orientation="vertical"
      :aria-valuemin="rightMin"
      :aria-valuemax="rightMax"
      :aria-valuenow="rightWidth"
      aria-label="调整右侧栏宽度"
      tabindex="0"
      @pointerdown="rightGripDown"
      @pointermove="rightGripMove"
      @pointerup="rightGripUp"
      @pointercancel="rightGripUp"
      @dblclick="resetRightWidth"
      @keydown="rightGripKey"
    ></div>

    <!-- 右侧栏：**竖排标签条** + 内容。收起＝收内容，标签留着（点一下就展开到那个标签） -->
    <aside
      v-if="currentId && (!readOnlyChat || resourceTabs.length > 0) && !pendingRepo"
      v-show="view === 'chat'"
      class="right-panel"
      :class="{ collapsed: panelCollapsed, fullscreen: panelFullscreen, 'resource-open': activeResource }"
      :style="panelCollapsed || panelFullscreen ? null : { width: `${rightWidth}px` }"
    >
      <nav class="panel-tabs">
        <!-- 收起/展开放在标签条**最上面**：原先在最下边（margin-top:auto 顶到底），不好找 -->
        <button
          class="panel-toggle-btn"
          :title="panelCollapsed ? '展开面板' : '收起面板'"
          @click="togglePanel"
        >
          {{ panelCollapsed ? '‹' : '›' }}
        </button>
        <!-- 全屏：图标用内联 SVG，不依赖字体里的符号（免得缺字变方块）。
             四角向外＝进入，四角向内＝退出；Esc 也能退。 -->
        <button
          class="panel-toggle-btn"
          :class="{ active: panelFullscreen }"
          :title="panelFullscreen ? '退出全屏（Esc）' : '全屏'"
          @click="togglePanelFullscreen"
        >
          <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
            <path
              v-if="!panelFullscreen"
              d="M6 2H2v4M10 2h4v4M6 14H2v-4M10 14h4v-4"
              fill="none"
              stroke="currentColor"
              stroke-width="1.6"
              stroke-linecap="round"
            />
            <path
              v-else
              d="M2 6h4V2M14 6h-4V2M2 10h4v4M14 10h-4v4"
              fill="none"
              stroke="currentColor"
              stroke-width="1.6"
              stroke-linecap="round"
            />
          </svg>
        </button>
        <button
          v-for="tab in (readOnlyChat ? [] : panelTabs)"
          :key="tab.key"
          class="panel-tab"
          :class="{ active: !activeResource && activeTab === tab.key }"
          :title="tab.label"
          @click="selectTab(tab.key)"
        >
          <span class="panel-tab-text">{{ tab.label }}</span>
          <i v-if="tab.dot" class="plan-dot" :class="tab.dot"></i>
        </button>
      </nav>

      <div v-if="!panelCollapsed" class="panel-body" @click="onResourceLink">
        <nav v-if="resourceTabs.length" class="resource-tabs" aria-label="打开的资源">
          <button v-if="!readOnlyChat" type="button" class="resource-tab"
            :class="{ active: !activeResource && activeTab === 'code' }"
            @click="selectCodeTab">代码</button>
          <div v-for="tab in resourceTabs" :key="tab.key" class="resource-tab"
            :class="{ active: activeResource === tab.key }">
            <button type="button" class="resource-tab-title" :title="tab.title"
              :aria-pressed="activeResource === tab.key" @click="selectResource(tab.key)">{{ tab.title }}</button>
            <button type="button" class="resource-tab-close" :aria-label="'关闭 ' + tab.title"
              @click="closeResource(tab.key)">×</button>
          </div>
        </nav>
        <ResourcePanel v-for="tab in resourceTabs" v-show="!changesPage && activeResource === tab.key"
          :key="tab.key" :session-id="currentId" :link="tab.link"
          :active="!changesPage && activeResource === tab.key"
          @title="tab.title = $event" @changes="openChanges" />

        <!-- 本轮改动：从聊天流的角标点进来的内嵌页（盖在当前标签上，不占竖标签） -->
        <ChangesPanel
          v-if="changesPage"
          :session-id="currentId"
          :changes="changesPage"
          @close="changesPage = null"
        />
        <template v-else-if="!activeResource && ['code', 'memory', 'pulls'].includes(activeTab)">
          <div v-if="sessionRepositories.length > 0" class="repo-bar">
            <select class="repo-branch" aria-label="仓库" :value="selectedRepoId ?? ''"
              @change="selectBrowseRepository(Number(($event.target as HTMLSelectElement).value))">
              <option value="" disabled>请选择仓库</option>
              <option v-for="repo in sessionRepositories" :key="repo.id" :value="repo.id">
                {{ repo.full_name }} · {{ repo.platform === 'github' ? 'GitHub' : 'Gitee' }}
              </option>
            </select>
          </div>
          <p v-if="repositoryListError" class="repo-error">{{ repositoryListError }}</p>
          <template v-else-if="selectedRepoId || sessionRepositories.length === 0 && repositoriesLoaded">
            <component :is="activeTab === 'code' ? RepoPanel : activeTab === 'memory' ? MemoryPanel : PrPanel"
              :key="currentId + ':' + selectedRepoId" :session-id="currentId" :repository-id="selectedRepoId" />
          </template>
        </template>
        <!-- Token：本会话消耗（只读聚合；缺数据的轮次会如实说出来，不显示成 0） -->
        <SessionEnvironmentPanel v-else-if="!activeResource && activeTab === 'environment'"
          :key="currentId" :session-id="currentId" :repositories="sessionRepositories"
          :repository-error="repositoryListError" />
        <UsagePanel
          v-else-if="!activeResource && activeTab === 'usage'"
          v-model:show-usage="showUsage"
          :session-id="currentId"
        />
      </div>
    </aside>

    <!-- 设置页（整页工作台）：左下角「设置」打开；左菜单按角色显示。
         当前在哪一栏由 App 持有（它同时负责写 hash），设置页只发意图上来。 -->
    <SettingsPage
      v-if="view === 'settings'"
      :panel="settingsPanel"
      :role="authUser.role"
      :user-id="authUser.id"
      @close="view = 'chat'"
      @panel="settingsPanel = $event"
      @reset-layout="resetLayout"
    />

    <ClarificationDialog
      v-if="clarification && !readOnlyChat"
      :info="clarification"
      :busy="clarificationBusy"
      @submit="submitClarification"
      @close="clarification = null"
    />

    <CredentialRequestDialog
      v-if="pendingInterrupt?.kind === 'command_environment' && pendingInterruptOpen && !readOnlyChat"
      :key="pendingInterrupt.interrupt_id" :info="pendingInterrupt" :busy="pendingInterruptBusy"
      @submit="submitCredentialRequest" @cancel="submitInterrupt({ choice: 'deny' })" @close="pendingInterruptOpen = false"
    />
    <GitApprovalDialog
      v-else-if="pendingInterrupt && pendingInterruptOpen && !readOnlyChat"
      :info="pendingInterrupt"
      :busy="pendingInterruptBusy"
      @resolve="submitInterrupt({ choice: $event })"
      @close="pendingInterruptOpen = false"
    />

    <div v-if="archiveDialog" class="modal-mask" @click.self="!archivingId && (archiveDialog = null)"
      @keydown.esc.stop="!archivingId && (archiveDialog = null)">
      <section class="modal" role="dialog" aria-modal="true" aria-label="会话仍有未完成任务">
        <header class="modal-head"><h2>这个会话还有 {{ archiveDialog.preflight.tasks.length }} 个未完成任务</h2></header>
        <div class="modal-body">
          <ul class="archive-task-list">
            <li v-for="task in archiveDialog.preflight.tasks" :key="task.task_id">
              <strong>#{{ task.task_id }} {{ task.title || '未命名任务' }}</strong>
              <div>{{ task.repository }} · {{ task.branch || '未绑定分支' }} · {{ task.status === 'pr_open' ? '已有 PR' : '进行中' }}</div>
              <p>{{ task.summary }}</p>
            </li>
          </ul>
          <p>归档并续接会将对话、仓库和未完成任务移到新会话，保留本地提交和未提交的改动。废弃任务不会关闭远端 PR。</p>
          <p v-if="archiveDialog.error" class="modal-error" role="alert">{{ archiveDialog.error }}</p>
        </div>
        <footer class="modal-foot">
          <button type="button" class="btn" :disabled="Boolean(archivingId)" @click="archiveDialog = null">取消</button>
          <button type="button" class="btn" :disabled="Boolean(archivingId)"
            @click="archiveSession(archiveDialog.sessionId, archiveDialog.preflight.task_version)">废弃任务并归档</button>
          <button type="button" class="primary" :disabled="Boolean(archivingId)"
            @click="archiveSession(archiveDialog.sessionId, archiveDialog.preflight.task_version, true)">归档并续接</button>
        </footer>
      </section>
    </div>

    <div v-if="branchDialog" class="modal-mask" @click.self="closeBranchDialog"
      @keydown.esc.stop="closeBranchDialog">
      <form class="modal" role="dialog" aria-modal="true" aria-label="创建分支会话"
        @submit.prevent="confirmBranchSession">
        <header class="modal-head"><h2>创建分支会话</h2></header>
        <div class="modal-body">
          <p class="branch-dialog-description">新会话会沿用已有对话和仓库，并使用独立的工作区。原会话的方案、任务和未提交改动都会留在原会话。</p>
          <p v-if="branchDialog.error" class="modal-error" role="alert">{{ branchDialog.error }}</p>
        </div>
        <footer class="modal-foot">
          <button type="button" class="btn" :disabled="branchDialog.busy" @click="closeBranchDialog">取消</button>
          <button type="submit" class="primary" :disabled="branchDialog.busy">创建分支</button>
        </footer>
      </form>
    </div>
    <div v-if="repositoryDialog" class="modal-mask" @click.self="closeRepositoryDialog"
      @keydown.esc.stop="closeRepositoryDialog">
      <form class="modal" role="dialog" aria-modal="true" aria-label="添加仓库" @submit.prevent="saveRepositoryBinding">
        <header class="modal-head"><h2>添加仓库</h2></header>
        <div class="modal-body repository-dialog-fields">
          <p v-if="catalogLoading" class="hint">正在加载仓库…</p>
          <p v-else-if="catalogError" class="hint" role="alert">{{ catalogError }}</p>
          <button v-else-if="!registeredRepositories.length" type="button" class="btn"
            @click="openRepositorySettings">前往设置添加仓库</button>
          <RepositoryPicker v-else v-model="repositoryDialog.input.repository_id" label="仓库"
            :repositories="registeredRepositories" :disabled="repositoryDialog.saving"
            :used-ids="sessionRepositories.map((repo) => repo.repository_id)" />
          <p v-if="repositoryDialog.error" class="modal-error" role="alert">{{ repositoryDialog.error }}</p>
        </div>
        <footer class="modal-foot">
          <button type="button" class="btn" :disabled="repositoryDialog.saving" @click="closeRepositoryDialog">取消</button>
          <button type="submit" class="primary"
            :disabled="repositoryDialog.saving || catalogLoading || !!catalogError || !repositoryDialog.input.repository_id">
            {{ repositoryDialog.saving ? '添加中…' : '添加' }}
          </button>
        </footer>
      </form>
    </div>

    <div v-if="createError" class="modal-mask" @click.self="createError = ''">
      <section class="modal" role="dialog" aria-modal="true" aria-label="无法创建会话">
        <header class="modal-head">
          <strong>无法创建会话</strong>
          <button class="icon-btn" type="button" aria-label="关闭" @click="createError = ''">×</button>
        </header>
        <div class="modal-body">
          <p class="modal-error">{{ createError }}</p>
          <p class="field-note">
            请确认仓库地址正确，并检查当前账号的 Gitee / GitHub 令牌是否有该仓库权限。
          </p>
        </div>
        <footer class="modal-foot">
          <button class="btn" type="button" @click="createError = ''">关闭</button>
          <button
            class="btn btn-primary"
            type="button"
            @click="createError = ''; settingsPanel = 'basic'; view = 'settings'"
          >
            打开代码平台设置
          </button>
        </footer>
      </section>
    </div>

  </div>
</template>
