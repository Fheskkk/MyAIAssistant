/** 账本日期/金额纯函数：本地日历日，分与元精确转换，不使用浮点汇总。 */
import type { AccountingType } from '../api/accounting'

export function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

export function isoDate(year: number, monthZeroBased: number, day: number): string {
  const date = new Date(year, monthZeroBased, day)
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`
}

export function todayIso(now = new Date()): string {
  return isoDate(now.getFullYear(), now.getMonth(), now.getDate())
}

export function monthRange(value: string): { start: string; end: string } {
  if (!/^\d{4}-\d{2}$/.test(value)) {
    throw new Error('月份格式必须为 YYYY-MM')
  }
  const [yearText, monthText] = value.split('-')
  const year = Number(yearText)
  const monthNumber = Number(monthText)
  if (monthNumber < 1 || monthNumber > 12) {
    throw new Error('月份格式必须为 YYYY-MM')
  }
  return {
    start: isoDate(year, monthNumber - 1, 1),
    end: isoDate(year, monthNumber, 0),
  }
}

export function currentMonth(now = new Date()): string {
  return `${now.getFullYear()}-${pad2(now.getMonth() + 1)}`
}

export function shiftMonth(month: string, delta: number): string {
  const { start } = monthRange(month)
  const [year, monthNumber] = start.split('-').map(Number)
  const date = new Date(year, monthNumber - 1 + delta, 1)
  return currentMonth(date)
}

export function formatMinor(minor: number, withSymbol = false): string {
  const sign = minor < 0 ? '-' : ''
  const absolute = Math.abs(minor)
  const value = `${Math.floor(absolute / 100)}.${pad2(absolute % 100)}`
  if (!withSymbol) return `${sign}${value}`
  return `${sign}¥${value}`
}

export function signedMinor(minor: number, type: AccountingType): string {
  return `${type === 'EXPENSE' ? '-' : '+'}¥${formatMinor(minor)}`
}

export function percent(part: number, total: number): number {
  return total > 0 ? Math.max(0, Math.min(100, (part / total) * 100)) : 0
}

export function monthLabel(month: string): string {
  const [year, monthNumber] = month.split('-')
  return `${year} 年 ${Number(monthNumber)} 月`
}
