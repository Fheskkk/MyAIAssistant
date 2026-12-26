import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  listCategories: vi.fn(),
  listTransactions: vi.fn(),
  getStats: vi.fn(),
  getAccountingMeta: vi.fn(),
  createTransaction: vi.fn(),
  updateTransaction: vi.fn(),
  deleteTransaction: vi.fn(),
}))

vi.mock('../src/api/accounting', () => api)

import {
  categories, meta, monthSummary, reloadAccountingForServerChange, reloadAll,
  resetAccountingView, revision, saveTransaction, removeTransaction,
} from '../src/stores/accounting'
import {
  homeItems, homeLoading, refreshHome, resetHome, resetHomeState,
} from '../src/accounting/home'
import { settings } from '../src/stores/settings'

const category = {
  id: 'cat-food', name: '餐饮', emoji: '🍲', type: 'EXPENSE',
  parent_id: 'cat-group', sort_order: 0, is_deleted: false,
}
const txn = {
  id: 'txn-1', type: 'EXPENSE', amount_minor: 2580, amount: '25.80',
  category_id: 'cat-food', category_name: '餐饮', parent_category_name: '饮食',
  date: '2026-12-05', note: '午饭',
}
const summary = {
  expense_total_minor: 2580, income_total_minor: 0, balance_minor: -2580,
  category_totals: { EXPENSE: [], INCOME: [] },
  daily_totals: { EXPENSE: [], INCOME: [] },
}

beforeEach(() => {
  vi.clearAllMocks()
  resetAccountingView()
  resetHomeState()
  settings.serverBase = 'http://server-a.test'
  api.listCategories.mockResolvedValue({ items: [category] })
  api.listTransactions.mockResolvedValue({ items: [txn], total: 1, has_more: false })
  api.getStats.mockResolvedValue(summary)
  api.getAccountingMeta.mockResolvedValue({
    earliest_date: '2026-12-05', latest_date: '2026-12-05',
  })
  api.createTransaction.mockResolvedValue(txn)
  api.updateTransaction.mockResolvedValue(txn)
  api.deleteTransaction.mockResolvedValue({})
})

describe('mobile accounting shared state', () => {
  it('loads categories, meta and current month summary', async () => {
    await reloadAll()
    expect(categories.value).toHaveLength(1)
    expect(meta.value.earliest_date).toBe('2026-12-05')
    expect(monthSummary.value?.expense_total_minor).toBe(2580)
    const range = api.getStats.mock.calls[0].slice(0, 2)
    expect(range[0]).toMatch(/^\d{4}-\d{2}-01$/)
  })

  it('saves, bumps revision and reports failure without success', async () => {
    const input = {
      type: 'EXPENSE' as const, amount: '25.80', category_id: 'cat-food',
      date: '2026-12-05', note: '',
    }
    const before = revision.value
    expect(await saveTransaction(input)).toEqual(txn)
    expect(api.createTransaction).toHaveBeenCalledWith(input)
    expect(revision.value).toBe(before + 1)

    api.createTransaction.mockRejectedValue(new Error('分类无效'))
    expect(await saveTransaction(input)).toBeNull()
    expect(revision.value).toBe(before + 1)
    expect(await removeTransaction('txn-1')).toBe(true)
    expect(api.deleteTransaction).toHaveBeenCalledWith('txn-1')
  })

  it('does not let stale category responses overwrite a newer generation', async () => {
    let resolveOld: (value: unknown) => void = () => {}
    api.listCategories.mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve }))
    const oldLoad = reloadAll()
    resetAccountingView()
    api.listCategories.mockResolvedValueOnce({ items: [category] })
    await reloadAll()
    resolveOld({ items: [{ ...category, id: 'old-server-category' }] })
    await oldLoad
    expect(categories.value.map((item) => item.id)).toEqual(['cat-food'])
  })

  it('切换服务器后旧服务器的分类、明细和汇总全部替换为新服务器数据', async () => {
    const notesOf = (): string[] => homeItems.value.flatMap((item) =>
      item.kind === 'day' ? item.section.rows.map((row) => row.note) : [])

    await reloadAll()
    await resetHome()
    expect(categories.value.map((item) => item.name)).toContain('餐饮')
    expect(notesOf()).toContain('午饭')

    const salaryCategory = { ...category, id: 'cat-side', name: '副业' }
    const salaryTxn = {
      ...txn, id: 'txn-9', category_id: 'cat-side', category_name: '副业',
      type: 'INCOME', note: '稿费',
    }
    api.listCategories.mockResolvedValue({ items: [salaryCategory] })
    api.listTransactions.mockResolvedValue({ items: [salaryTxn], total: 1, has_more: false })
    api.getStats.mockResolvedValue({ ...summary, expense_total_minor: 0, income_total_minor: 2580 })

    await reloadAccountingForServerChange()

    expect(categories.value.map((item) => item.name)).toEqual(['副业'])
    expect(monthSummary.value?.income_total_minor).toBe(2580)
    expect(notesOf()).toEqual(['稿费'])
  })
})

describe('home history loading', () => {
  it('builds year/month/day items from the loaded chunk', async () => {
    await resetHome()
    expect(homeLoading.value).toBe(false)
    expect(homeItems.value.some((item) => item.kind === 'year')).toBe(true)
    expect(homeItems.value.some((item) => item.kind === 'month')).toBe(true)
    expect(homeItems.value.some((item) => item.kind === 'day')).toBe(true)
    expect(api.listTransactions).toHaveBeenCalledWith(
      expect.stringMatching(/^\d{4}-\d{2}-01$/),
      expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/),
      '', 1, expect.objectContaining({ keyword: '', categoryIds: null }),
    )
  })

  it('follows pagination inside a six-month chunk', async () => {
    api.listTransactions
      .mockResolvedValueOnce({ items: [txn], total: 2, has_more: true })
      .mockResolvedValueOnce({ items: [{ ...txn, id: 'txn-2' }], total: 2, has_more: false })
    await resetHome()
    expect(api.listTransactions).toHaveBeenCalledTimes(2)
    expect(api.listTransactions.mock.calls[1][3]).toBe(2)
  })

  it('invalidates stale history responses after leaving the page', async () => {
    let resolvePage: (value: unknown) => void = () => {}
    api.listTransactions.mockReturnValueOnce(new Promise((resolve) => { resolvePage = resolve }))
    const pending = resetHome()
    resetHomeState()
    resolvePage({ items: [txn], total: 1, has_more: false })
    await pending
    expect(homeItems.value).toHaveLength(0)
  })

  it('空账本首次加载到底后，别处新增一笔账再刷新也能拉出来', async () => {
    api.getAccountingMeta.mockResolvedValueOnce({ earliest_date: null, latest_date: null })
    api.listTransactions.mockResolvedValueOnce({ items: [], total: 0, has_more: false })
    await resetHome()
    expect(homeItems.value).toHaveLength(0)

    await refreshHome()
    const found = homeItems.value.some((item) =>
      item.kind === 'day' && item.section.rows.some((row) => row.note === '午饭'))
    expect(found).toBe(true)
  })
})
