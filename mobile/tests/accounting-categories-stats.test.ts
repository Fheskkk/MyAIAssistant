import { describe, expect, it } from 'vitest'
import type { AccountingCategory, AccountingStats } from '../src/api/accounting'
import { categoryGroups, resolveDefaultCategory } from '../src/accounting/categories'
import { categoryShares, dailyBars } from '../src/accounting/stats'

const parent: AccountingCategory = {
  id: 'p1', name: '饮食', emoji: '🍜', type: 'EXPENSE', parent_id: null,
  sort_order: 0, is_deleted: false,
}
const meal: AccountingCategory = {
  id: 'meal', name: '餐饮', emoji: '🍲', type: 'EXPENSE', parent_id: 'p1',
  sort_order: 1, is_deleted: false,
}
const fruit: AccountingCategory = {
  id: 'fruit', name: '水果', emoji: '🍎', type: 'EXPENSE', parent_id: 'p1',
  sort_order: 0, is_deleted: false,
}
const deleted: AccountingCategory = { ...meal, id: 'old', is_deleted: true }

describe('category tree', () => {
  it('filters deleted and sorts children by sort_order', () => {
    const groups = categoryGroups([parent, meal, fruit, deleted], 'EXPENSE')
    expect(groups).toHaveLength(1)
    expect(groups[0].children.map((cat) => cat.id)).toEqual(['fruit', 'meal'])
    expect(categoryGroups([parent], 'EXPENSE')).toHaveLength(0)
    expect(categoryGroups([parent], 'EXPENSE', true)).toHaveLength(1)
  })

  it('prefers valid recent category then first leaf', () => {
    const cats = [parent, fruit, meal]
    expect(resolveDefaultCategory(cats, 'EXPENSE', ['meal'])).toBe('meal')
    expect(resolveDefaultCategory(cats, 'EXPENSE', ['missing'])).toBe('fruit')
    expect(resolveDefaultCategory(cats, 'EXPENSE', [], 'meal')).toBe('meal')
  })
})

describe('stats presentation mapping', () => {
  const stats: AccountingStats = {
    expense_total_minor: 300,
    income_total_minor: 0,
    balance_minor: -300,
    category_totals: {
      EXPENSE: [
        { category_id: 'meal', name: '餐饮', emoji: '🍲', parent_name: '饮食', total_minor: 200 },
        { category_id: 'fruit', name: '水果', emoji: '🍎', parent_name: '饮食', total_minor: 100 },
      ],
      INCOME: [],
    },
    daily_totals: { EXPENSE: [{ date: '2026-12-05', total_minor: 300 }], INCOME: [] },
    daily_category_totals: {
      EXPENSE: [
        { date: '2026-12-05', category_id: 'fruit', name: '水果', total_minor: 100 },
        { date: '2026-12-05', category_id: 'meal', name: '餐饮', total_minor: 200 },
      ],
      INCOME: [],
    },
  }

  it('assigns colors by category rank and exact shares', () => {
    const result = categoryShares(stats, 'EXPENSE')
    expect(result.totalMinor).toBe(300)
    expect(result.shares.map((row) => row.colorIndex)).toEqual([0, 1])
    expect(result.shares[0].share).toBeCloseTo(2 / 3)
  })

  it('sorts daily segments largest first and maps category colors', () => {
    const bars = dailyBars(stats, 'EXPENSE')
    expect(bars).toHaveLength(1)
    expect(bars[0].dayOfMonth).toBe(5)
    expect(bars[0].segments.map((seg) => seg.categoryId)).toEqual(['meal', 'fruit'])
    expect(bars[0].segments[0].colorIndex).toBe(0)
    expect(bars[0].segments[0].share).toBeCloseTo(2 / 3)
  })
})
