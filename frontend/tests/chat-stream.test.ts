import assert from 'node:assert/strict'
import test from 'node:test'

import { consumeStream, type ChatEvent } from '../src/lib/api.ts'

const runId = 'a'.repeat(32)

test('SSE resume binds the cursor to the original run and suppresses duplicate frames', async (t) => {
  const calls: string[] = []
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    calls.push(url)
    return new Response(
      'id: 1\ndata: {"type":"ai","content":"first"}\n\n' +
      'id: 2\ndata: {"type":"done"}\n\n',
    )
  })
  const first = new Response('id: 1\ndata: {"type":"ai","content":"first"}\n\n', {
    headers: { 'X-Run-ID': runId },
  })
  const events: ChatEvent[] = []
  assert.equal(await consumeStream('session', first, (event) => events.push(event)), true)
  assert.deepEqual(calls, [`/chat/session/stream?after=1&run_id=${runId}`])
  assert.deepEqual(events.map((event) => event.type), ['ai', 'done'])
})

test('an expired original run falls back to persisted history', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 410 }))
  const first = new Response('id: 1\ndata: {"type":"ai","content":"first"}\n\n', {
    headers: { 'X-Run-ID': runId },
  })
  assert.equal(await consumeStream('session', first, () => {}), false)
  assert.equal(fetch.mock.callCount(), 1)

  const expired = new Response('event: stream_expired\ndata: {}\n\n', {
    headers: { 'X-Run-ID': runId },
  })
  assert.equal(await consumeStream('session', expired, () => {}), false)
  assert.equal(fetch.mock.callCount(), 1)
})

test('approval pauses the original stream without reconnecting or marking the round as done', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 410 }))
  const first = new Response(
    'id: 1\ndata: {"type":"reasoning","agent":"coder","content":"before pause"}\n\n' +
    'id: 2\ndata: {"type":"approval","approval":{"approval_id":1}}\n\n',
    { headers: { 'X-Run-ID': runId } },
  )
  const events: ChatEvent[] = []
  assert.equal(await consumeStream('session', first, (event) => events.push(event)), false)
  assert.deepEqual(events.map((event) => event.type), ['reasoning', 'approval'])
  assert.equal(fetch.mock.callCount(), 0)
})
