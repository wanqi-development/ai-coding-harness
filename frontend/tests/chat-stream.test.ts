import assert from 'node:assert/strict'
import test from 'node:test'

import { consumeStream, subscribeExecution, type ChatEvent } from '../src/lib/api.ts'

const executionId = 'a'.repeat(32)

test('SSE resume binds the cursor to the original execution and suppresses duplicate frames', async (t) => {
  const calls: string[] = []
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    calls.push(url)
    return new Response(
      'id: 1\ndata: {"type":"ai","content":"first"}\n\n' +
      'id: 2\ndata: {"type":"done"}\n\n',
    )
  })
  const first = new Response('id: 1\ndata: {"type":"ai","content":"first"}\n\n', {
    headers: { 'X-Execution-ID': executionId, 'X-Run-ID': 'logical-turn' },
  })
  const events: ChatEvent[] = []
  assert.equal(await consumeStream('session', first, (event) => events.push(event)), true)
  assert.deepEqual(calls, [`/chat/session/stream?after=1&execution_id=${executionId}`])
  assert.deepEqual(events.map((event) => event.type), ['ai', 'done'])
})

test('an expired original execution falls back to persisted history', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 410 }))
  const first = new Response('id: 1\ndata: {"type":"ai","content":"first"}\n\n', {
    headers: { 'X-Execution-ID': executionId, 'X-Run-ID': 'logical-turn' },
  })
  assert.equal(await consumeStream('session', first, () => {}), false)
  assert.equal(fetch.mock.callCount(), 1)

  const expired = new Response('event: stream_expired\ndata: {}\n\n', {
    headers: { 'X-Execution-ID': executionId, 'X-Run-ID': 'logical-turn' },
  })
  assert.equal(await consumeStream('session', expired, () => {}), false)
  assert.equal(fetch.mock.callCount(), 1)
})

test('interrupt pauses the original stream without reconnecting or marking the round as done', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 410 }))
  const first = new Response(
    'id: 1\ndata: {"type":"reasoning","agent":"coder","content":"before pause"}\n\n' +
    'id: 2\ndata: {"type":"interrupt","interrupt":{"interrupt_id":1}}\n\n',
    { headers: { 'X-Execution-ID': executionId, 'X-Run-ID': 'logical-turn' } },
  )
  const events: ChatEvent[] = []
  assert.equal(await consumeStream('session', first, (event) => events.push(event)), false)
  assert.deepEqual(events.map((event) => event.type), ['reasoning', 'interrupt'])
  assert.equal(fetch.mock.callCount(), 0)
})

test('a logical run ID alone cannot resume an execution cursor', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 410 }))
  const first = new Response('id: 1\ndata: {"type":"ai","content":"first"}\n\n', {
    headers: { 'X-Run-ID': 'logical-turn' },
  })
  assert.equal(await consumeStream('session', first, () => {}), false)
  assert.equal(fetch.mock.callCount(), 0)
})


test('a queued resume waits for the same execution instead of expiring the cursor', async (t) => {
  const calls: string[] = []
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    calls.push(url)
    return calls.length === 1 ? new Response(null, { status: 425 }) : new Response('ready')
  })
  const result = await subscribeExecution('session', executionId, 0)
  assert.equal(await result.text(), 'ready')
  assert.deepEqual(calls, Array(2).fill(`/chat/session/stream?after=0&execution_id=${executionId}`))
})
