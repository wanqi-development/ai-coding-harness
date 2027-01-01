import assert from 'node:assert/strict'
import test from 'node:test'

import { consumeStream, openExecutionStream, subscribeExecution, type ChatEvent, type ExecutionSnapshot } from '../src/lib/api.ts'
import { ensureAssistant } from '../src/lib/runMessages.ts'

const executionId = 'a'.repeat(32)
const runId = 'logical-turn'
const streamHeaders = { 'X-Execution-ID': executionId, 'X-Run-ID': runId }
const frame = (id: number, event: ChatEvent) => `id: ${id}\ndata: ${JSON.stringify(event)}\n\n`
const snapshot = (overrides: Partial<ExecutionSnapshot> = {}): ExecutionSnapshot => ({
  run_id: runId, execution_id: executionId, last_seq: 2100, status: 'running', done: false,
  record: null, events: [{ type: 'progress_text', content: 'snapshot' }], ...overrides,
})
const snapshotResponse = (value = snapshot()) => Response.json(value)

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

test('refresh loads the snapshot first and consumes only frames after its watermark', async (t) => {
  const calls: string[] = []
  let text = ''
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    calls.push(url)
    if (url.includes('/snapshot?')) return snapshotResponse()
    return new Response(frame(2100, { type: 'progress_text', content: 'duplicate' }) +
      frame(2101, { type: 'progress_text', content: '+suffix' }) + frame(2102, { type: 'done' }),
    { headers: streamHeaders })
  })
  const response = await openExecutionStream('session', executionId, (value) => {
    text = value.events.map((event) => event.content ?? '').join('')
  })
  assert.equal(response!.headers.get('X-Stream-After'), '2100')
  assert.equal(await consumeStream('session', response!, (event) => { text += event.content ?? '' }), true)
  assert.equal(text, 'snapshot+suffix')
  assert.deepEqual(calls, [`/chat/session/snapshot?execution_id=${executionId}`,
    `/chat/session/stream?after=2100&execution_id=${executionId}`])
})

for (const reason of ['control event', 'HTTP 410', 'sequence gap', 'malformed JSON']) {
  test(`${reason} reloads and replaces the snapshot before resuming`, async (t) => {
    const calls: string[] = []
    let text = 'stale'
    t.mock.method(globalThis, 'fetch', async (url: string) => {
      calls.push(url)
      if (reason === 'HTTP 410' && calls.length === 1) return new Response(null, { status: 410 })
      if (url.includes('/snapshot?')) return snapshotResponse()
      return new Response(frame(2101, { type: 'progress_text', content: '+suffix' }) +
        frame(2102, { type: 'done' }), { headers: streamHeaders })
    })
    const body = reason === 'control event' ? 'event: stream_expired\ndata: {}\n\n'
      : reason === 'sequence gap' ? frame(4, { type: 'progress_text', content: 'must not append' })
      : reason === 'malformed JSON' ? 'id: 1\ndata: {broken}\n\n' : ''
    const response = new Response(body, { headers: streamHeaders })
    assert.equal(await consumeStream('session', response, (event) => { text += event.content ?? '' },
      undefined, { retryMilliseconds: 0, onSnapshot: (value) => { text = value.events[0].content! } }), true)
    assert.equal(text, 'snapshot+suffix')
    assert.ok(calls.includes(`/chat/session/stream?after=2100&execution_id=${executionId}`))
    assert.ok(!calls.some((url) => url.includes('after=4')))
  })
}

test('temporary failures and repeated EOF keep retrying the same execution and applied cursor', async (t) => {
  const calls: string[] = []
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    calls.push(url)
    if (calls.length === 1) throw new TypeError('network offline')
    if (calls.length === 2) return new Response(null, { status: 503 })
    if (calls.length === 3) return new Response('event: stream_unavailable\ndata: {}\n\n')
    if (calls.length === 4) return new Response('')
    return new Response(frame(1, { type: 'progress_text', content: 'duplicate' }) + frame(2, { type: 'done' }))
  })
  const events: ChatEvent[] = []
  assert.equal(await consumeStream('session', new Response(frame(1, { type: 'ai', content: 'first' }),
    { headers: streamHeaders }), (event) => events.push(event), undefined, { retryMilliseconds: 0 }), true)
  assert.deepEqual(calls, Array(5).fill(`/chat/session/stream?after=1&execution_id=${executionId}`))
  assert.deepEqual(events.map((event) => event.type), ['ai', 'done'])
})

test('snapshot requests retry temporary failures and cannot use a cached response', async (t) => {
  let calls = 0
  t.mock.method(globalThis, 'fetch', async (_url: string, options: RequestInit) => {
    calls++
    assert.equal(options.cache, 'no-store')
    if (calls === 1) throw new TypeError('offline')
    if (calls === 2) return new Response(null, { status: 503 })
    return snapshotResponse(snapshot({ done: true, status: 'completed' }))
  })
  const response = await openExecutionStream('session', executionId, () => {}, undefined, runId, 0)
  assert.equal(await consumeStream('session', response!, () => {}), true)
  assert.equal(calls, 3)
})

test('a durable snapshot without an aligned cursor is polled until terminal state', async (t) => {
  let calls = 0
  const received: ExecutionSnapshot[] = []
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    assert.ok(url.includes('/snapshot?'))
    calls++
    return snapshotResponse(snapshot({ last_seq: null, events: [], done: calls === 2,
      status: calls === 2 ? 'completed' : 'running' }))
  })
  const response = await openExecutionStream('session', executionId, (value) => { received.push(value) },
    undefined, runId, 0)
  assert.equal(await consumeStream('session', response!, () => {}), true)
  assert.equal(received.length, 2)
})

for (const status of ['completed', 'paused', 'cancelled']) {
  test(`terminal ${status} snapshots need no SSE connection`, async (t) => {
    const fetch = t.mock.method(globalThis, 'fetch', async () => snapshotResponse(snapshot({
      done: true, status, last_seq: null, events: [],
    })))
    const response = await openExecutionStream('session', executionId, () => {})
    const events: ChatEvent[] = []
    assert.equal(await consumeStream('session', response!, (event) => events.push(event)), true)
    assert.deepEqual(events, [{ type: 'done', paused: status === 'paused', cancelled: status === 'cancelled' }])
    assert.equal(fetch.mock.callCount(), 1)
  })
}

test('cancelling during retries stops all subsequent requests', async (t) => {
  const controller = new AbortController()
  const fetch = t.mock.method(globalThis, 'fetch', async () => {
    controller.abort()
    return new Response(null, { status: 503 })
  })
  await assert.rejects(consumeStream('session', new Response('', { headers: streamHeaders }), () => {},
    controller.signal, { retryMilliseconds: 0 }), { name: 'AbortError' })
  assert.equal(fetch.mock.callCount(), 1)
})

test('a snapshot keeps paused and cancelled flags even if the status read preceded the final frame', async (t) => {
  let flag = 'paused'
  t.mock.method(globalThis, 'fetch', async () => snapshotResponse(snapshot({
    done: true, status: 'running', events: [{ type: 'done', [flag]: true }],
  })))
  for (flag of ['paused', 'cancelled']) {
    const response = await openExecutionStream('session', executionId, () => {})
    const events: ChatEvent[] = []
    assert.equal(await consumeStream('session', response!, (event) => events.push(event)), true)
    assert.deepEqual(events, [{ type: 'done', paused: flag === 'paused', cancelled: flag === 'cancelled' }])
  }
})

test('switching sessions cancels an idle response reader', async () => {
  const controller = new AbortController()
  let cancelled = false
  const response = new Response(new ReadableStream({ cancel() { cancelled = true } }), { headers: streamHeaders })
  const consumed = consumeStream('session', response, () => {}, controller.signal)
  controller.abort()
  await assert.rejects(consumed, { name: 'AbortError' })
  assert.equal(cancelled, true)
})

test('cancelling snapshot polling stops recovery without switching executions', async (t) => {
  const controller = new AbortController()
  const fetch = t.mock.method(globalThis, 'fetch', async () => snapshotResponse(snapshot({ last_seq: null })))
  await assert.rejects(openExecutionStream('session', executionId, () => { controller.abort() }, controller.signal),
    { name: 'AbortError' })
  assert.equal(fetch.mock.callCount(), 1)
})

for (const override of [{ execution_id: 'b'.repeat(32) }, { run_id: 'other-turn' }, { last_seq: -1 }]) {
  test(`rejects an invalid snapshot ${JSON.stringify(override)}`, async (t) => {
    t.mock.method(globalThis, 'fetch', async () => snapshotResponse(snapshot(override)))
    let applied = false
    await assert.rejects(openExecutionStream('session', executionId, () => { applied = true }, undefined, runId, 0),
      /快照与当前执行不匹配/)
    assert.equal(applied, false)
  })
}

test('a reconnect never accepts a response belonging to a different logical turn', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => new Response(frame(1, { type: 'done' }), {
    headers: { ...streamHeaders, 'X-Run-ID': 'another-turn' },
  }))
  await assert.rejects(consumeStream('session', new Response('', { headers: streamHeaders }), () => {},
    undefined, { retryMilliseconds: 0 }), /输出流所属轮次不匹配/)
})

test('a reconnect never accepts a response belonging to a different execution', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => new Response(frame(1, { type: 'done' }), {
    headers: { ...streamHeaders, 'X-Execution-ID': 'b'.repeat(32) },
  }))
  await assert.rejects(consumeStream('session', new Response('', { headers: streamHeaders }), () => {},
    undefined, { retryMilliseconds: 0 }), /输出流所属执行不匹配/)
})

test('render callback errors are propagated and never retried as network failures', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => snapshotResponse())
  const error = new TypeError('render failed')
  await assert.rejects(openExecutionStream('session', executionId, () => { throw error }), error)
  assert.equal(fetch.mock.callCount(), 1)
  await assert.rejects(consumeStream('session', new Response(frame(1, { type: 'ai', content: 'text' }),
    { headers: streamHeaders }), () => { throw error }), error)
  assert.equal(fetch.mock.callCount(), 1)
})

test('resume executions replace the same logical assistant message using their own cursor', async (t) => {
  const messages: { role: string; runId?: string; content: string }[] = []
  let activeExecution = executionId
  const calls: string[] = []
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    calls.push(url)
    if (url.includes('/snapshot?')) return snapshotResponse(snapshot({ execution_id: activeExecution,
      last_seq: 1, events: [{ type: 'progress_text', content: activeExecution === executionId ? 'before' : 'before+after' }] }))
    return new Response(frame(2, { type: 'done' }))
  })
  for (const eid of [executionId, 'b'.repeat(32)]) {
    activeExecution = eid
    const response = await openExecutionStream('session', eid, (value) => {
      const message = ensureAssistant(messages, value.run_id, () => ({ role: 'assistant', content: '' }))
      message.content = value.events.map((event) => event.content ?? '').join('')
    })
    assert.equal(await consumeStream('session', response!, () => {}), true)
  }
  assert.equal(messages.length, 1)
  assert.equal(messages[0].content, 'before+after')
  assert.ok(calls.includes(`/chat/session/stream?after=1&execution_id=${'b'.repeat(32)}`))
})
