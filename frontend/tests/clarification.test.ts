import assert from 'node:assert/strict'
import test from 'node:test'
import {
  CLARIFICATION_OTHER_MAX_LENGTH,
  clarificationAnswerLabels,
  clarificationAnswers,
  clarificationSteps,
} from '../src/lib/clarification.ts'

const option = { intent: 'plan', label: '先出方案', description: '', value: '' }
const info = {
  id: 'clarification-1',
  steps: [
    { id: 'intent', question: '希望怎么做？', options: [option] },
    { id: 'scope', question: '涉及哪些模块？', options: [option] },
  ],
}

test('mixed answers follow step order and only submit the selected answer', () => {
  const selected = { scope: 'other', intent: 0 } as const
  const drafts = { intent: '切换选项后保留的草稿', scope: '  只改后端\n和测试  ' }
  const answers = clarificationAnswers(info.steps, selected, drafts)
  assert.deepEqual(answers, [
    { step_id: 'intent', choice: 0 },
    { step_id: 'scope', other: '只改后端\n和测试' },
  ])
  assert.deepEqual(clarificationAnswerLabels(info, answers), ['先出方案', '只改后端\n和测试'])
  assert.deepEqual(clarificationAnswers(info.steps, { ...selected, intent: 'other' }, drafts)[0], {
    step_id: 'intent',
    other: drafts.intent,
  })
})

test('blank, oversized and unavailable answers cannot complete the submission', () => {
  assert.deepEqual(clarificationAnswers(info.steps, { intent: 'other', scope: 5 }, { intent: '  ' }), [])
  const max = '😀'.repeat(CLARIFICATION_OTHER_MAX_LENGTH)
  assert.equal(clarificationAnswers(info.steps, { intent: 'other' }, { intent: max }).length, 1)
  assert.deepEqual(clarificationAnswers(info.steps, { intent: 'other' }, { intent: max + '字' }), [])
})

test('restored single-question clarifications also support a custom answer', () => {
  const legacy = { id: 'legacy', question: '怎么处理？', options: [option] }
  const answers = clarificationAnswers(clarificationSteps(legacy), { intent: 'other' }, { intent: '先排查' })
  assert.deepEqual(answers, [{ step_id: 'intent', other: '先排查' }])
})
