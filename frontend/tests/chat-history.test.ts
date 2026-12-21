import assert from 'node:assert/strict'
import test from 'node:test'
import { getChatPage, getChatSnapshot } from '../src/lib/chatHistory.ts'

test('history keeps chat text, todos and metadata without showing plan or review cards', async (t) => {
  const user = { id: 10, type: 'user', content: '执行方案' }
  const parts = [
    { kind: 'text', content: 'Review 完成' },
    { kind: 'todos', items: [{ content: '验收', status: 'pending' }] },
  ]
  const assistant = { id: 13, type: 'assistant', extra: { execution_id: 'E', parts } }
  t.mock.method(globalThis, 'fetch', async () => Response.json({
    items: [
      user,
      { id: 11, type: 'plan', content: '方案全文' },
      { id: 12, type: 'review', extra: { review: { review_id: 1 } } },
      assistant,
    ],
    has_more: true, next_before_id: 10,
  }))
  assert.deepEqual(await getChatPage('s'), {
    items: [user, assistant], has_more: true, next_before_id: 10,
  })
})

test('older archived pages skip card-only results using the original record cursor', async (t) => {
  const requests: string[] = []
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    requests.push(url)
    return requests.length === 1
      ? Response.json({ items: [{ type: 'review' }, { type: 'plan' }], has_more: true, next_before_id: 18 })
      : Response.json({ items: [{ id: 17, type: 'assistant', content: '更早的回复' }], has_more: false, next_before_id: null })
  })
  const page = await getChatPage('s', 20, true)
  assert.deepEqual(requests, [
    '/sessions/s/archive/records?limit=20&before_id=20',
    '/sessions/s/archive/records?limit=20&before_id=18',
  ])
  assert.deepEqual(page.items.map((item) => item.id), [17])
  assert.equal(page.has_more, false)
})

test('embedded cards leave no placeholder and never replace the assistant response', async (t) => {
  const cards = [{ kind: 'plan', content: '方案' }, { kind: 'review', content: '审查报告' }]
  const text = { kind: 'text', content: '正常回复' }
  t.mock.method(globalThis, 'fetch', async () => Response.json({
    items: [
      { id: 1, type: 'assistant', extra: { parts: cards } },
      { id: 2, type: 'assistant', extra: { parts: [...cards, text] } },
      { id: 3, type: 'assistant', content: '保留正文', extra: { parts: cards } },
    ],
    has_more: false, next_before_id: null,
  }))
  assert.deepEqual((await getChatPage('s')).items, [
    { id: 2, type: 'assistant', extra: { parts: [text] } },
    { id: 3, type: 'assistant', content: '保留正文', extra: { parts: [] } },
  ])
})

test('resuming a run filters cards from the exact assistant snapshot and keeps its identity', async (t) => {
  const text = { kind: 'text', content: '继续执行' }
  const extra = { execution_id: 'E2', output_snapshot_status: 'final', parts: [text] }
  const record = { id: 8, type: 'assistant', run_id: 'R', extra }
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    assert.equal(url, '/sessions/s/records?limit=1&run_id=R')
    return Response.json({ items: [
      { ...record, extra: { ...extra, parts: [{ kind: 'plan' }, text, { kind: 'review' }] } },
    ] })
  })
  assert.deepEqual(await getChatSnapshot('s', 'R'), record)
})
