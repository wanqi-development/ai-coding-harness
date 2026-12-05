import assert from 'node:assert/strict'
import test from 'node:test'

import { formatMessageTime } from '../src/lib/messageTime.ts'

process.env.TZ = 'Asia/Shanghai'

test('message timestamps use local calendar days and the agreed date formats', () => {
  const now = new Date('2026-12-05T11:00:00Z')
  assert.equal(formatMessageTime('2026-12-05T10:30:00Z', now), '18:30')
  assert.equal(formatMessageTime('2026-12-04T10:30:00Z', now), '星期五 18:30')
  assert.equal(formatMessageTime('2026-11-29T10:30:00Z', now), '星期日 18:30')
  assert.equal(formatMessageTime('2026-11-28T10:30:00Z', now), '11/28 18:30')
  assert.equal(formatMessageTime('2026-11-23T10:30:00Z', now), '11/23 18:30')
  assert.equal(formatMessageTime('2025-06-23T10:30:00Z', now), '2025/06/23 18:30')
  assert.equal(formatMessageTime('', now), '')
})

test('midnight and year boundaries follow the browser date', () => {
  const now = new Date('2026-12-31T16:30:00Z')
  assert.equal(formatMessageTime('2026-12-31T16:05:00Z', now), '00:05')
  assert.equal(formatMessageTime('2026-12-31T15:30:00Z', now), '星期四 23:30')
})
