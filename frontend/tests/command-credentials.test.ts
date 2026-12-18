import assert from 'node:assert/strict'
import test from 'node:test'

import { InterruptExpiredError, getPendingInterrupt, resumeInterrupt } from '../src/lib/api.ts'

test('submits temporary credentials through the unified endpoint and returns the continuation ID', async (t) => {
  Object.defineProperty(globalThis, 'document', { value: { cookie: '' }, configurable: true })
  t.after(() => Reflect.deleteProperty(globalThis, 'document'))
  const values = { TEST_TOKEN: 'synthetic-form-value' }
  const request = t.mock.method(globalThis, 'fetch', async (url: string, init: RequestInit) => {
    assert.equal(url, '/sessions/session-a/interrupts/request-a/resume')
    assert.equal(init.method, 'POST')
    assert.deepEqual(JSON.parse(String(init.body)), { mode: 'task', values })
    return Response.json({ interrupt_id: 'request-a', run_id: 'turn-a', execution_id: 'continuation-a' })
  })

  const response = await resumeInterrupt('session-a', 'request-a', { mode: 'task', values })
  assert.equal(response.execution_id, 'continuation-a')
  assert.equal(request.mock.callCount(), 1)
})

test('distinguishes an expired request from a retryable conflict', async (t) => {
  Object.defineProperty(globalThis, 'document', { value: { cookie: '' }, configurable: true })
  t.after(() => Reflect.deleteProperty(globalThis, 'document'))
  let status = 410
  t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: '申请暂不可提交' }, { status }))
  const submit = () => resumeInterrupt('session-a', 'request-a', { mode: 'command', values: { TEST_TOKEN: 'example' } })

  await assert.rejects(submit, InterruptExpiredError)
  status = 409
  await assert.rejects(submit, (error) => error instanceof Error && !(error instanceof InterruptExpiredError))
})

test('pending and decision use the same interrupt ID and keep the logical turn', async (t) => {
  Object.defineProperty(globalThis, 'document', { value: { cookie: '' }, configurable: true })
  t.after(() => Reflect.deleteProperty(globalThis, 'document'))
  const pending = { interrupt_id: 'pause', run_id: 'turn', execution_id: 'first' }
  t.mock.method(globalThis, 'fetch', async (url: string, init: RequestInit) => {
    if (url === '/sessions/s/interrupts/pending') return Response.json(pending)
    assert.equal(url, '/sessions/s/interrupts/pause/resume')
    assert.deepEqual(JSON.parse(String(init.body)), { choice: 'allow' })
    return Response.json({ ...pending, execution_id: 'second' })
  })
  const info = await getPendingInterrupt('s')
  assert.ok(info)
  const result = await resumeInterrupt('s', info.interrupt_id, { choice: 'allow' })
  assert.equal(result.run_id, info.run_id)
  assert.equal(result.execution_id, 'second')
})
