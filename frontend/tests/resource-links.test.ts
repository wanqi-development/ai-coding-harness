import assert from 'node:assert/strict'
import test from 'node:test'

import { parseResourceLink, resourceKey, resourceUrl } from '../src/lib/resourceLinks.ts'

const origin = 'http://localhost:5173'
const repo = 'https://github.com/acme/demo.git'
const parse = (href: string) => parseResourceLink(href, 'here', repo, origin)

test('chat file links resolve the current workspace, preserving their line anchor', () => {
  const file = parse('app.py:42')
  assert.deepEqual(file, { kind: 'workspace', path: 'app.py', line: 42, ref: '' })
  assert.deepEqual(parse('/ai_coding/project/demo/app.py#L42'), file)
  assert.equal(resourceKey(file!), resourceKey(parse('app.py#L99')!))
  assert.equal(resourceUrl('here', file!), '/sessions/here/resources/workspace/app.py?line=42')
  assert.equal(resourceUrl('here', file!, 49152, 'rev-1'),
    '/sessions/here/resources/workspace/app.py?offset=49152&version=rev-1')
})

test('skill-creator links open the existing sandbox preview and respect the chat', () => {
  for (const area of ['drafts', 'imports']) {
    const path = `skill-creator/${area}/here/agent-search/SKILL.md`
    const file = parse(`/ai_coding/${path}#L3`)
    assert.deepEqual(file, { kind: 'sandbox', path, line: 3, ref: '' })
    assert.equal(resourceUrl('here', file!), `/sessions/here/resources/sandbox/${path}?line=3`)
    assert.equal(parse(`/ai_coding/${path.replace('/here/', '/another/')}`), null)
  }
})

test('PR, pinned repository links, memory and published artifacts stay scoped to the current chat', () => {
  assert.equal(parse('https://github.com/acme/demo/pull/34')?.kind, 'pr')
  assert.equal(parse('https://github.com/acme/demo/blob/feature/fix/src/a.ts#L21')?.path, 'feature/fix/src/a.ts')
  assert.equal(parse('/memories/github/acme/demo/history/changes.md')?.kind, 'memory')
  assert.equal(parse('resources/plan/12')?.path, '12')
  assert.equal(parse('/sessions/here/resources/artifact/uuid')?.kind, 'artifact')
  assert.equal(parse('/sessions/elsewhere/resources/plan/12'), null)
  assert.equal(parse('/sessions/here/resources/artifact/uuid?download=true'), null)
  assert.equal(parse('https://github.com/another/demo/blob/main/app.py'), null)
  assert.equal(parse('https://example.test/docs/page.html'), null)
})
