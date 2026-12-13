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

  const repo = 'https://github.com/team/backend'
  const frontend = { repo_url: 'https://github.com/team/frontend', alias: 'frontend' }
  assert.equal((await createSession(repo)).sessionId, 'session-1')
  assert.equal((await createSession(repo, [frontend])).sessionId, 'session-2')
  assert.deepEqual(calls, [
    { repo_url: repo, reuse_existing: false },
    { repo_url: repo, reuse_existing: false, additional_repositories: [frontend] },
  ])
})
