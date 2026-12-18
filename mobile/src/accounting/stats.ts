/** 统计页展示映射：颜色顺序、占比、每日堆叠段；金额仍来自后端整数分。 */
import type { AccountingStats, AccountingType, CategoryTotal } from '../api/accounting'

export interface CategoryShare extends CategoryTotal {
  share: number
  colorIndex: number
}

export interface DayBarSegment {
  categoryId: string
  colorIndex: number
  share: number
  totalMinor: number
}

export interface DayBar {
  date: string
  dayOfMonth: number
  totalMinor: number
  segments: DayBarSegment[]
}

export function categoryShares(
  stats: AccountingStats | null,
  type: AccountingType,
): { totalMinor: number; shares: CategoryShare[] } {
  const rows = stats?.category_totals?.[type] ?? []
  const total = rows.reduce((sum, row) => sum + row.total_minor, 0)
  return {
    totalMinor: total,
    shares: rows.map((row, index) => ({
      ...row,
      colorIndex: index,
      share: total > 0 ? row.total_minor / total : 0,
    })),
  }
}

export function dailyBars(
  stats: AccountingStats | null,
  type: AccountingType,
): DayBar[] {
  const totals = stats?.daily_totals?.[type] ?? []
  const byDay = new Map<string, Array<{ category_id: string; total_minor: number }>>()
  for (const row of stats?.daily_category_totals?.[type] ?? []) {
    const list = byDay.get(row.date) ?? []
    list.push(row)
    byDay.set(row.date, list)
  }
  const colorById = new Map(
    (stats?.category_totals?.[type] ?? []).map((row, index) => [row.category_id, index]),
  )
  return totals.map((day) => {
    const segments = (byDay.get(day.date) ?? [])
      .slice()
      .sort((a, b) => b.total_minor - a.total_minor)
      .map((row) => ({
        categoryId: row.category_id,
        colorIndex: colorById.get(row.category_id) ?? 0,
        totalMinor: row.total_minor,
        share: day.total_minor > 0 ? row.total_minor / day.total_minor : 0,
      }))
    return {
      date: day.date,
      dayOfMonth: Number(day.date.slice(8, 10)),
      totalMinor: day.total_minor,
      segments,
    }
  })
}
