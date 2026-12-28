import type { ChatEvent, SessionRepository } from './api.ts'
import type { ResourceLink } from './resourceLinks.ts'

export function changeKey(event: ChatEvent): string | undefined {
  if (event.type === 'plan_changed' && event.plan_id) return 'plan/' + event.plan_id
  if (event.type === 'memory_changed' && event.repository_id) return 'memory/' + event.repository_id
}

export function resourceChangeKey(link: ResourceLink, repositories: SessionRepository[]) {
  if (link.kind === 'plan') return 'plan/' + link.path
  if (link.kind === 'memory') {
    const binding = repositories.find((item) => item.id === link.repositoryId)
    if (binding) return 'memory/' + binding.repository_id
  }
}

// Snapshot replay and live streams can deliver the same committed change.
export function markChange(versions: Map<string, number>, seen: Set<string>, event: ChatEvent) {
  const key = changeKey(event)
  if (!key || (event.change_id && seen.has(event.change_id))) return false
  if (event.change_id) seen.add(event.change_id)
  versions.set(key, (versions.get(key) ?? 0) + 1)
  return true
}

export function planLink(planId: number) {
  return '[查看方案 #' + planId + '](/resources/plan/' + planId + ')'
}
