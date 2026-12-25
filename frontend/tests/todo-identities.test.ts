import assert from 'node:assert/strict'
import test from 'node:test'
import { normalizeTodos, todoIdentity, todosAllDone } from '../src/lib/todos.ts'

test('stable IDs survive stream and persisted snapshot normalization', () => {
  const tree = [{ id: 't2', content: '实施', status: 'in_progress', children: [
    { id: 'call-a.0', content: '子任务', status: 'completed' },
  ] }]
  assert.deepEqual(normalizeTodos(JSON.parse(JSON.stringify(tree))), tree)
})

test('renaming and reordering keep identities while equal text stays distinct', () => {
  const before = [
    { id: 't1', content: '同名', status: 'completed' },
    { id: 't2', content: '同名', status: 'in_progress' },
  ]
  const after = [{ ...before[1], content: '改名' }, before[0]]
  assert.equal(todoIdentity(before, 1), todoIdentity(after, 0))
  assert.notEqual(todoIdentity(before, 0), todoIdentity(before, 1))
})

test('old string and ID-free records retain their existing compatibility path', () => {
  const items = normalizeTodos(['旧项', { content: '旧项', status: 'completed' }])
  assert.deepEqual(items, [{ content: '旧项', status: 'pending' }, { content: '旧项', status: 'completed' }])
  assert.notEqual(todoIdentity(items, 0), todoIdentity(items, 1))
  assert.deepEqual(normalizeTodos(null), [])
  assert.equal(todosAllDone(normalizeTodos([{ id: 't1', content: '完成', status: 'completed' }])), true)
})
