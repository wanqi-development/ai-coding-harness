import assert from 'node:assert/strict'
import test from 'node:test'
import { assistantForRun, ensureAssistant, prependHistory, replayParts } from '../src/lib/runMessages.ts'
import { getAssistantSnapshot } from '../src/lib/api.ts'

test('a resumed run keeps its original assistant item even when a card follows it', () => {
  const first = { role: 'assistant', runId: 'R1', parts: ['before'] }
  const card = { role: 'assistant', parts: ['plan'] }
  const items = [{ role: 'user', parts: ['request'] }, first, card]
  for (const delta of ['resume', 'resume again']) {
    const target = ensureAssistant(items, 'R1', () => assert.fail('duplicate placeholder'))
    assert.equal(target, first)
    target.parts.push(delta)
  }
  assert.equal(assistantForRun(items, 'R2'), undefined)
  assert.deepEqual(first.parts, ['before', 'resume', 'resume again'])
  assert.deepEqual(card.parts, ['plan'])
})

test('when the snapshot is missing, only one placeholder is created across successive resumes', () => {
  const items: { role: string; runId?: string }[] = []
  const first = ensureAssistant(items, 'R1', () => ({ role: 'assistant' }))
  assert.equal(first.runId, 'R1')
  assert.equal(ensureAssistant(items, 'R1', () => assert.fail('duplicate')), first)
  ensureAssistant(items, 'R2', () => ({ role: 'assistant' }))
  assert.deepEqual(items.map((item) => item.runId), ['R1', 'R2'])
})

test('pagination retains live state and the persisted position without merging unrelated records', () => {
  const old = { role: 'assistant', runId: 'R', content: 'before' }
  const current = { ...old, content: 'after' }
  const legacy = { role: 'assistant', content: 'legacy' }
  const card = { role: 'assistant', content: 'review' }
  const items = prependHistory([legacy, old], [card, current])
  assert.deepEqual(items, [legacy, current, card])
  assert.equal(items[1], current)
})

test('snapshot and replay show a single copy of the longest available draft', () => {
  const draft = { kind: 'text', content: 'hello' }
  const progress = { kind: 'progress_text', source: 'main:model', content: 'hel' }
  assert.deepEqual(replayParts([draft, progress]), [draft])
  const later = { ...progress, content: 'hello world' }
  assert.deepEqual(replayParts([draft, later]), [later])
  const other = { ...progress, source: 'handoff:tool' }
  assert.deepEqual(replayParts([draft, other]), [draft, other])
})

test('snapshot fetch targets the logical run, independently of the previous execution', async (t) => {
  const row = { id: 5, type: 'assistant', run_id: 'R', extra: { execution_id: 'A' } }
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    assert.equal(url, '/sessions/s/records?limit=1&run_id=R')
    return Response.json({ items: [row] })
  })
  assert.deepEqual(await getAssistantSnapshot('s', 'R'), row)
})
