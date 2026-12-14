import assert from 'node:assert/strict'
import test from 'node:test'

import { createSession } from '../src/lib/api.ts'

test('explicit new session requests do not reuse an existing repository session', async (t) => {
  Object.defineProperty(globalThis, 'document', { value: { cookie: '' }, configurable: true })
  t.after(() => Reflect.deleteProperty(globalThis, 'document'))
  const calls: unknown[] = []
  t.mock.method(globalThis, 'fetch', async (url: string, init: RequestInit) => {
    assert.equal(url, '/sessions')
    assert.equal(init.method, 'POST')
    calls.push(JSON.parse(String(init.body)))
    return Response.json({ session_id: `session-${calls.length}`, reused: false })
  })

  const repo = 12
  const frontend = { repository_id: 34, alias: 'frontend' }
  assert.equal((await createSession(repo)).sessionId, 'session-1')
  assert.equal((await createSession(repo, [frontend])).sessionId, 'session-2')
  assert.deepEqual(calls, [
    { repository_id: repo, reuse_existing: false },
    { repository_id: repo, reuse_existing: false, additional_repositories: [frontend] },
  ])
})
