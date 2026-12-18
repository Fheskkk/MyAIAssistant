/** 金额与月份纯函数：移动端不做浮点累加，所有合计来自后端整数分。 */
export function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

export function isoDate(year: number, monthZero: number, day: number): string {
  const date = new Date(year, monthZero, day)
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`
}

export function todayIso(now = new Date()): string {
  return isoDate(now.getFullYear(), now.getMonth(), now.getDate())
}

export function currentMonth(now = new Date()): string {
  return `${now.getFullYear()}-${pad2(now.getMonth() + 1)}`
}

export function monthRange(value: string): { start: string; end: string } {
  if (!/^\d{4}-\d{2}$/.test(value)) throw new Error('月份格式不正确')
  const [year, month] = value.split('-').map(Number)
  if (month < 1 || month > 12) throw new Error('月份格式不正确')
  return { start: isoDate(year, month - 1, 1), end: isoDate(year, month, 0) }
}

export function shiftMonth(value: string, delta: number): string {
  const [year, month] = value.split('-').map(Number)
  return currentMonth(new Date(year, month - 1 + delta, 1))
}

export function formatMinor(minor: number, symbol = false): string {
  const sign = minor < 0 ? '-' : ''
  const abs = Math.abs(minor)
  const amount = `${Math.floor(abs / 100)}.${pad2(abs % 100)}`
  return `${sign}${symbol ? '¥' : ''}${amount}`
}
