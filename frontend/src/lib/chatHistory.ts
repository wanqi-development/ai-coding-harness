import { getAssistantSnapshot, getRecords, type RecordItem } from './api.ts'

import { planLink } from './panelChanges.ts'

export type ChatRecord = RecordItem & { type: 'user' | 'assistant' }

export function chatRecords(record: RecordItem): ChatRecord[] {
  const { type, extra } = record
  if (type === 'plan' && Number.isSafeInteger(extra?.plan_id) && extra.plan_id > 0) {
    return [{ ...record, type: 'assistant', run_id: null, content: planLink(extra.plan_id),
      extra: { plan_id: extra.plan_id } }]
  }
  if (type !== 'user' && type !== 'assistant') return []

  // 旧消息可能把卡片嵌在 parts 内，不能让它们被回放成普通文本。
  if (type === 'assistant' && Array.isArray(extra?.parts)) {
    const parts = extra.parts.filter((part: { kind?: string } | null) =>
      part?.kind !== 'plan' && part?.kind !== 'review',
    )
    if (parts.length !== extra.parts.length) {
      if (!parts.length && !record.content && !extra.clarification) return []
      return [{ ...record, type, extra: { ...extra, parts } }]
    }
  }
  return [{ ...record, type }]
}

/** 服务端按原始记录分页。整页都被隐藏时继续向前，避免更早的对话无法访问。 */
export async function getChatPage(id: string, before: number | null = null, archived = false) {
  while (true) {
    const page = await getRecords(id, before, 20, archived)
    const items = page.items.flatMap(chatRecords)
    const next = page.next_before_id
    if (items.length || !page.has_more || next === null || (before !== null && next >= before)) {
      return { ...page, items }
    }
    before = next
  }
}

/** 续接和收尾按逻辑轮次读取快照，沿用历史列表的卡片过滤规则。 */
export async function getChatSnapshot(id: string, runId: string): Promise<ChatRecord | undefined> {
  const record = await getAssistantSnapshot(id, runId)
  return record && chatRecords(record)[0]
}
