import assert from 'node:assert/strict'
import test from 'node:test'
import type { ChatEvent, RecordItem, SessionRepository } from '../src/lib/api.ts'
import { chatRecords } from '../src/lib/chatHistory.ts'
import { markChange, planLink, resourceChangeKey } from '../src/lib/panelChanges.ts'
import { prependHistory } from '../src/lib/runMessages.ts'

const target = { path: '12', ref: '', line: null }

test('plan changes target one resource and deduplicate live and replayed events', () => {
  const versions = new Map<string, number>()
  const seen = new Set<string>()
  const first: ChatEvent = { type: 'plan_changed', plan_id: 12, change_id: 'one', record_id: 51 }
  assert.equal(markChange(versions, seen, first), true)
  assert.equal(markChange(versions, seen, { ...first }), false)
  assert.equal(markChange(versions, seen, { ...first, change_id: 'two', record_id: undefined }), true)
  assert.equal(versions.get(resourceChangeKey({ ...target, kind: 'plan' }, [])!), 2)
  assert.equal(versions.has(resourceChangeKey({ ...target, kind: 'plan', path: '13' }, [])!), false)
  assert.equal(markChange(versions, seen, { type: 'plan_changed' }), false)
  assert.equal(resourceChangeKey({ ...target, kind: 'review' }, []), undefined)
})

test('memory links use session bindings but publications use repository IDs', () => {
  const repos = [{ id: 3, repository_id: 7 }, { id: 7, repository_id: 21 }] as SessionRepository[]
  const key = (repositoryId: number) => resourceChangeKey({ ...target, kind: 'memory', repositoryId }, repos)
  const versions = new Map<string, number>()
  markChange(versions, new Set(), { type: 'memory_changed', repository_id: 7, change_id: 'x' })
  assert.equal(versions.get(key(3)!), 1)
  assert.equal(versions.has(key(7)!), false)
  assert.equal(key(21), undefined)
})

test('one stable plan link survives history pagination and does not replace the assistant reply', () => {
  const [card] = chatRecords({ id: 51, type: 'plan', run_id: 'r', content: '旧正文',
    extra: { plan_id: 12, status: 'closed' } } as RecordItem)
  assert.equal(card?.content, planLink(12))
  assert.equal(card?.run_id, null)
  const original = { role: 'assistant', recordId: 51, runId: undefined }
  const reply = { role: 'assistant', recordId: 52, runId: 'r' }
  assert.deepEqual(prependHistory([original], [{ ...original }, reply]), [original, reply])
})
