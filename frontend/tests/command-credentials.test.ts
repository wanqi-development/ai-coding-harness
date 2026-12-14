import assert from 'node:assert/strict'
import test from 'node:test'

import { CredentialRequestExpiredError, submitCommandCredentials } from '../src/lib/api.ts'

test('submits temporary credentials through the dedicated endpoint and returns the continuation ID', async (t) => {
  Object.defineProperty(globalThis, 'document', { value: { cookie: '' }, configurable: true })
  t.after(() => Reflect.deleteProperty(globalThis, 'document'))
  const values = { TEST_TOKEN: 'synthetic-form-value' }
  const request = t.mock.method(globalThis, 'fetch', async (url: string, init: RequestInit) => {
    assert.equal(url, '/sessions/session-a/environment-requests/request-a')
    assert.equal(init.method, 'POST')
    assert.deepEqual(JSON.parse(String(init.body)), { mode: 'task', values })
    return Response.json({ approval_id: 'request-a', run_id: 'continuation-a' })
  })

  const response = await submitCommandCredentials('session-a', 'request-a', 'task', values)
  assert.equal(response.run_id, 'continuation-a')
  assert.equal(request.mock.callCount(), 1)
})

test('distinguishes an expired request from a retryable conflict', async (t) => {
  Object.defineProperty(globalThis, 'document', { value: { cookie: '' }, configurable: true })
  t.after(() => Reflect.deleteProperty(globalThis, 'document'))
  let status = 410
  t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: '申请暂不可提交' }, { status }))
  const submit = () => submitCommandCredentials('session-a', 'request-a', 'command', { TEST_TOKEN: 'example' })

  await assert.rejects(submit, CredentialRequestExpiredError)
  status = 409
  await assert.rejects(submit, (error) => error instanceof Error && !(error instanceof CredentialRequestExpiredError))
})
