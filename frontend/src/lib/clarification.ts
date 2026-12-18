import type {
  ClarificationAnswer,
  ClarificationInfo,
  ClarificationStep,
} from './api'

export const CLARIFICATION_OTHER_MAX_LENGTH = 2000
export const CREDENTIAL_INPUT_NOTICE = '请勿在对话中输入密码、Token 或 API Key，敏感内容可能会被自动脱敏。'

/** 新旧协议归一：旧记录只有一个 question/options。 */
export function clarificationSteps(info: ClarificationInfo): ClarificationStep[] {
  if (info.steps?.length) return info.steps
  if (info.question && info.options?.length) {
    return [{ id: 'intent', question: info.question, options: info.options }]
  }
  return []
}

/** 多步答案 → 面向用户的短摘要。 */
export function clarificationAnswerLabels(
  info: ClarificationInfo,
  answers: ClarificationAnswer[],
): string[] {
  const steps = clarificationSteps(info)
  return answers.flatMap((answer) => {
    const step = steps.find((item) => item.id === answer.step_id)
    if (!step) return []
    if (typeof answer.other === 'string') return [answer.other]
    const option = step.options[answer.choice]
    return option?.label ? [option.label] : []
  })
}

export function clarificationAnswers(
  steps: ClarificationStep[],
  selected: Partial<Record<string, number | 'other'>>,
  drafts: Partial<Record<string, string>>,
): ClarificationAnswer[] {
  return steps.flatMap((step): ClarificationAnswer[] => {
    const choice = selected[step.id]
    if (choice === 'other') {
      const other = drafts[step.id]?.trim()
      return other && Array.from(other).length <= CLARIFICATION_OTHER_MAX_LENGTH
        ? [{ step_id: step.id, other }]
        : []
    }
    return typeof choice === 'number' && step.options[choice]
      ? [{ step_id: step.id, choice }]
      : []
  })
}
