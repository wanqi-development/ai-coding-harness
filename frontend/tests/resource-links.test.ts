import assert from 'node:assert/strict'
import test from 'node:test'

import { parseResourceLink, resourceKey, resourceUrl, selectedRepositoryId, sessionResourceLink } from '../src/lib/resourceLinks.ts'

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

const repos = [{ id: 41, checkout_subdir: 'repos/repo-56', url: 'https://github.com/team/api' }, { id: 56, checkout_subdir: 'repos/repo-6', url: 'https://github.com/team/ui' }]

test('multiple repositories require a valid session selection regardless of order', () => {
  for (const list of [repos, [...repos].reverse()]) {
    assert.equal(selectedRepositoryId(list), undefined)
    assert.equal(selectedRepositoryId(list, 82), undefined)
    assert.equal(selectedRepositoryId(list, 56), 56)
  }
  assert.equal(selectedRepositoryId(repos.slice(1)), undefined)
})

test('same PR number in two repositories opens distinct resources pinned to the binding', () => {
  const resolve = (href: string) => sessionResourceLink(href, 'here', 'https://app.test', repos)
  const api = resolve('https://github.com/team/api/pull/39')!
  const ui = resolve('https://github.com/team/ui/pull/39')!
  assert.notEqual(resourceKey(api), resourceKey(ui))
  assert.equal(resourceUrl('here', ui), '/sessions/here/resources/pr/39?session_repo_id=56')
  assert.deepEqual(resolve(resourceUrl('here', api)), api)
  assert.equal(resolve('/resources/pr/39?session_repo_id=82'), null)
  assert.equal(resolve('/ai_coding/project/repos/repo-56/src/index.ts')?.repositoryId, 41)
  assert.equal(resolve('/ai_coding/project/repos/repo-6/src/index.ts')?.repositoryId, 56)
  assert.equal(resolve('src/index.ts')?.repositoryId, undefined)
})
