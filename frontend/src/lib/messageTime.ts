const DAY_MS = 24 * 60 * 60 * 1000
const WEEKDAYS = ['星期日', '星期一', '星期二', '星期三', '星期四', '星期五', '星期六']
const pad2 = (n: number) => String(n).padStart(2, '0')

function localCalendarDay(date: Date): number {
  return Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / DAY_MS
}

export function formatMessageTime(iso: string, now = new Date()): string {
  const at = new Date(iso)
  if (Number.isNaN(at.getTime())) return ''

  const time = `${pad2(at.getHours())}:${pad2(at.getMinutes())}`
  const daysAgo = localCalendarDay(now) - localCalendarDay(at)
  if (daysAgo === 0) return time
  if (daysAgo > 0 && daysAgo < 7) return `${WEEKDAYS[at.getDay()]} ${time}`

  const date = `${pad2(at.getMonth() + 1)}/${pad2(at.getDate())}`
  return at.getFullYear() === now.getFullYear() ? `${date} ${time}` : `${at.getFullYear()}/${date} ${time}`
}
