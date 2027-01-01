/** Logical assistant identity is local to the displayed session. Cards and legacy rows have no runId. */
interface TimelineItem {
  role: string
  runId?: string
  recordId?: number
}

export function assistantForRun<T extends TimelineItem>(messages: T[], runId: string): T | undefined {
  return messages.find((item) => item.role === 'assistant' && item.runId === runId)
}

// The history page may finish loading while the snapshot request is in flight.
// Recheck by logical ID before insertion and return the array's reactive item.
export function ensureAssistant<T extends TimelineItem>(messages: T[], runId: string, create: () => T): T {
  const existing = assistantForRun(messages, runId)
  if (existing) return existing
  messages.push({ ...create(), runId })
  return messages[messages.length - 1]
}

/** Keep the live Vue proxy when its older persisted snapshot enters the pagination window. */
export function prependHistory<T extends TimelineItem>(older: T[], current: T[]): T[] {
  const live = new Map(current.filter((m) => m.role === 'assistant' && m.runId).map((m) => [m.runId, m]))
  const included = new Set<string>()
  const result: T[] = []
  const records = new Set<number>()
  for (const item of [...older, ...current]) {
    if (item.recordId && records.has(item.recordId)) continue
    if (item.recordId) records.add(item.recordId)
    if (item.role !== 'assistant' || !item.runId) {
      result.push(item)
    } else if (!included.has(item.runId)) {
      included.add(item.runId)
      result.push(live.get(item.runId) ?? item)
    }
  }
  return result
}

/** A refresh can show the persisted draft before replay of its progress deltas catches up. */
export function replayParts<T extends { kind: string; content?: string; source?: string }>(parts: T[]): T[] {
  const draft = parts.filter((p) => p.kind === 'text').map((p) => p.content).join('')
  if (!draft) return parts
  const progress = [...parts].reverse().find((p) => p.kind === 'progress_text' && p.source?.startsWith('main:'))
  if (!progress?.content) return parts
  if (draft.startsWith(progress.content)) return parts.filter((p) => p !== progress)
  if (progress.content.startsWith(draft)) return parts.filter((p) => p.kind !== 'text')
  return parts
}
