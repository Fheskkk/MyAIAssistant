import { createApp, nextTick, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  listCategories: vi.fn(),
  listTransactions: vi.fn(),
  getStats: vi.fn(),
  createTransaction: vi.fn(),
  updateTransaction: vi.fn(),
  deleteTransaction: vi.fn(),
  createCategory: vi.fn(),
  updateCategory: vi.fn(),
  deleteCategory: vi.fn(),
  importAccountingCsv: vi.fn(),
  downloadAccountingCsv: vi.fn(),
}))

vi.mock('../src/api/accounting', () => api)
vi.mock('../src/stores/connectionEpoch', () => ({ connectionEpoch: ref(0) }))

import AccountingView from '../src/views/AccountingView.vue'

const category = {
  id: 'cat-food', name: '餐饮', emoji: '🍲', type: 'EXPENSE',
  parent_id: 'cat-food-group', sort_order: 0, updated_at_ms: 1, is_deleted: false,
}
const group = {
  ...category, id: 'cat-food-group', name: '饮食', parent_id: null,
}
const txn = {
  id: 'txn-1', type: 'EXPENSE', amount_minor: 2580, amount: '25.80',
  category_id: 'cat-food', category_name: '餐饮', parent_category_name: '饮食',
  date: '2026-12-05', note: '午饭', created_at_ms: 1, updated_at_ms: 1,
}
const stats = {
  start: '2026-12-01', end: '2026-12-31',
  expense_total_minor: 2580, expense_total: '25.80',
  income_total_minor: 0, income_total: '0.00',
  balance_minor: -2580, balance: '-25.80', totals: [],
  category_totals: {
    EXPENSE: [{ type: 'EXPENSE', category_id: 'cat-food', name: '餐饮', emoji: '🍲', parent_name: '饮食', total_minor: 2580, total: '25.80' }],
    INCOME: [],
  },
  daily_totals: {
    EXPENSE: [{ type: 'EXPENSE', date: '2026-12-05', total_minor: 2580, total: '25.80' }],
    INCOME: [],
  },
}

function flush(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0))
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(AccountingView).mount(host)
  return host
}

function button(host: HTMLElement, text: string): HTMLButtonElement {
  const found = Array.from(host.querySelectorAll('button'))
    .find((item) => item.textContent?.includes(text))
  if (!found) throw new Error(`button not found: ${text}`)
  return found as HTMLButtonElement
}

async function setValue(element: Element, value: string): Promise<void> {
  const input = element as HTMLInputElement | HTMLSelectElement
  input.value = value
  input.dispatchEvent(new Event(input.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }))
  await flush()
}

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
  api.listCategories.mockResolvedValue({ items: [group, category] })
  api.listTransactions.mockResolvedValue({ items: [txn], total: 1, has_more: false })
  api.getStats.mockResolvedValue(stats)
  api.createTransaction.mockResolvedValue(txn)
  api.updateTransaction.mockResolvedValue(txn)
  api.deleteTransaction.mockResolvedValue({ deleted: true })
  api.createCategory.mockResolvedValue(category)
  api.updateCategory.mockResolvedValue(category)
  api.deleteCategory.mockResolvedValue({ status: 'ok' })
  api.importAccountingCsv.mockResolvedValue({ imported: 1, skipped: 0, first_error: null, errors: [] })
  api.downloadAccountingCsv.mockResolvedValue(new Blob(['csv']))
  vi.spyOn(window, 'confirm').mockReturnValue(true)
})

describe('AccountingView', () => {
  it('loads monthly transactions and totals', async () => {
    const host = mount()
    await flush()
    expect(api.listTransactions).toHaveBeenCalled()
    expect(host.textContent).toContain('午饭')
    expect(host.textContent).toContain('饮食 / 餐饮')
    expect(host.textContent).toContain('-¥25.80')
    expect(host.textContent).toContain('支出')
  })

  it('creates a transaction and reloads after save', async () => {
    const host = mount()
    await flush()
    const before = api.listTransactions.mock.calls.length
    button(host, '记一笔').click()
    await nextTick()
    await setValue(host.querySelector('input[aria-label="金额（元）"]')!, '32.50')
    await setValue(host.querySelector('input[aria-label="业务日期"]')!, '2026-12-06')
    await setValue(host.querySelector('select[aria-label="二级分类"]')!, 'cat-food')
    await setValue(host.querySelector('input[aria-label="备注"]')!, '晚饭')
    button(host, '保存').click()
    await flush()
    expect(api.createTransaction).toHaveBeenCalledWith(expect.objectContaining({
      amount: '32.50', date: '2026-12-06', category_id: 'cat-food', note: '晚饭',
    }))
    expect(api.listTransactions.mock.calls.length).toBeGreaterThan(before)
    expect(api.getStats).toHaveBeenCalledTimes(2)
  })

  it('edits an existing transaction with its values', async () => {
    const host = mount()
    await flush()
    button(host, '编辑').click()
    await nextTick()
    const amount = host.querySelector('input[aria-label="金额（元）"]') as HTMLInputElement
    expect(amount.value).toBe('25.80')
    await setValue(amount, '26.00')
    button(host, '保存').click()
    await flush()
    expect(api.updateTransaction).toHaveBeenCalledWith('txn-1', expect.objectContaining({
      amount: '26.00', category_id: 'cat-food',
    }))
  })

  it('deletes after confirmation and reloads', async () => {
    const host = mount()
    await flush()
    button(host, '删除').click()
    await flush()
    expect(window.confirm).toHaveBeenCalled()
    expect(api.deleteTransaction).toHaveBeenCalledWith('txn-1')
    expect(api.listTransactions).toHaveBeenCalledTimes(2)
  })

  it('汇总读取失败时显示 — 而不是 0，并提供重试', async () => {
    api.listTransactions.mockResolvedValueOnce({ items: [txn], total: 1, has_more: false })
    api.getStats.mockRejectedValueOnce(new Error('汇总服务不可用'))
    const host = mount()
    await flush()

    expect(host.textContent).toContain('汇总服务不可用')
    expect(host.querySelectorAll('.summary-card strong')[0].textContent).toBe('—')
    const retry = [...host.querySelectorAll('button')].find((b) => b.textContent?.trim() === '重试')
    expect(retry).toBeTruthy()
  })

  it('空账本给出空态与「记一笔」入口', async () => {
    api.listTransactions.mockResolvedValueOnce({ items: [], total: 0, has_more: false })
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="accounting-empty"]')).not.toBeNull()
    const create = [...host.querySelectorAll('button')]
      .find((b) => b.textContent?.includes('记一笔'))
    expect(create).toBeTruthy()
  })

  it('shows category statistics and daily chart', async () => {
    const host = mount()
    await flush()
    button(host, '统计').click()
    await flush()
    expect(host.textContent).toContain('分类排行')
    expect(host.textContent).toContain('饮食 / 餐饮')
    expect(host.querySelector('[data-testid="mini-bar-chart"]')).toBeTruthy()
  })

  it('appends the next page and resets to page one on filter change', async () => {
    const host = mount()
    await flush()
    api.listTransactions.mockResolvedValueOnce({
      items: [txn], total: 2, page: 1, has_more: true,
    })
    api.listTransactions.mockResolvedValueOnce({
      items: [{ ...txn, id: 'txn-2', note: '第二页账目' }],
      total: 2, page: 2, has_more: false,
    })
    const monthInput = host.querySelector('input[type="month"]') as HTMLInputElement
    monthInput.dispatchEvent(new Event('change'))
    await flush()
    button(host, '加载更多').click()
    await flush()
    const calls = api.listTransactions.mock.calls
    expect(calls.at(-1)[0]).toMatchObject({ page: 2 })
    expect(host.textContent).toContain('第二页账目')
  })

  it('opens category manager and creates a child category', async () => {
    const host = mount()
    await flush()
    button(host, '分类').click()
    await nextTick()
    await setValue(host.querySelector('input[aria-label="分类名称"]')!, '水果')
    await setValue(host.querySelector('select[aria-label="上级分类"]')!, 'cat-food-group')
    button(host, '保存分类').click()
    await flush()
    expect(api.createCategory).toHaveBeenCalledWith(expect.objectContaining({
      name: '水果', parent_id: 'cat-food-group', type: 'EXPENSE',
    }))
  })
})
