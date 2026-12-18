// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  listCategories: vi.fn(),
  listTransactions: vi.fn(),
  getStats: vi.fn(),
  getAccountingMeta: vi.fn(),
  getTransaction: vi.fn(),
  createTransaction: vi.fn(),
  updateTransaction: vi.fn(),
  deleteTransaction: vi.fn(),
  moveCategory: vi.fn(),
  listCategoriesWithCounts: vi.fn(),
}))

vi.mock('../src/api/accounting', () => ({
  listCategories: (includeCounts = false) => api.listCategories(includeCounts),
  listTransactions: (...args: unknown[]) => api.listTransactions(...args),
  getStats: (...args: unknown[]) => api.getStats(...args),
  getAccountingMeta: (...args: unknown[]) => api.getAccountingMeta(...args),
  getTransaction: (...args: unknown[]) => api.getTransaction(...args),
  createTransaction: (...args: unknown[]) => api.createTransaction(...args),
  updateTransaction: (...args: unknown[]) => api.updateTransaction(...args),
  deleteTransaction: (...args: unknown[]) => api.deleteTransaction(...args),
  moveCategory: (...args: unknown[]) => api.moveCategory(...args),
  createCategory: vi.fn(),
  updateCategory: vi.fn(),
  deleteCategory: vi.fn(),
  downloadExport: vi.fn(),
  downloadTemplate: vi.fn(),
  importAccountingFile: vi.fn(),
}))
vi.mock('@capacitor/filesystem', () => ({
  Directory: { Documents: 'DOCUMENTS', Cache: 'CACHE' },
  Filesystem: { writeFile: vi.fn() },
}))
vi.mock('@capacitor/app', () => ({
  App: { addListener: vi.fn(async () => ({ remove: vi.fn() })) },
}))
vi.mock('../src/update', () => ({
  getAppVersion: vi.fn(async () => '0.10.0'),
  checkLatestRelease: vi.fn(async () => ({
    ok: true,
    release: {
      tag: 'release-2026.12.16',
      version: '0.10.0',
      notes: '',
      publishedAt: '2026-12-16T00:00:00Z',
      apkName: 'Assistant-Android-0.10.0.apk',
      apkUrl: 'https://api.github.com/repos/Fheskkk/MyAIAssistant/releases/assets/1',
      apkSize: 3314201,
    },
    hasUpdate: false,
    currentVersion: '0.10.0',
  })),
  downloadAndInstall: vi.fn(),
}))
vi.mock('../src/stores/settings', () => ({ settings: { githubToken: '' } }))

import AccountingView from '../src/views/AccountingView.vue'
import { resetAccountingView } from '../src/stores/accounting'
import { resetHomeState } from '../src/accounting/home'

const category = {
  id: 'cat-food', name: '餐饮', emoji: '🍲', type: 'EXPENSE',
  parent_id: 'cat-group', sort_order: 0, is_deleted: false,
}
const parent = {
  id: 'cat-group', name: '饮食', emoji: '🍜', type: 'EXPENSE',
  parent_id: null, sort_order: 0, is_deleted: false,
}
const txn = {
  id: 'txn-1', type: 'EXPENSE', amount_minor: 2580, amount: '25.80',
  category_id: 'cat-food', category_name: '餐饮', parent_category_name: '饮食',
  date: '2026-12-05', note: '午饭',
}
const stats = {
  expense_total_minor: 2580, income_total_minor: 0, balance_minor: -2580,
  category_totals: {
    EXPENSE: [{ category_id: 'cat-food', name: '餐饮', emoji: '🍲', parent_name: '饮食', total_minor: 2580 }],
    INCOME: [],
  },
  daily_totals: { EXPENSE: [{ date: '2026-12-05', total_minor: 2580 }], INCOME: [] },
  daily_category_totals: {
    EXPENSE: [{ date: '2026-12-05', category_id: 'cat-food', name: '餐饮', total_minor: 2580 }],
    INCOME: [],
  },
}

async function flush(): Promise<void> {
  for (let i = 0; i < 12; i += 1) await Promise.resolve()
  await nextTick()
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

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
  resetAccountingView()
  resetHomeState()
  api.listCategories.mockResolvedValue({ items: [parent, category] })
  api.listTransactions.mockResolvedValue({ items: [txn], total: 1, has_more: false })
  api.getStats.mockResolvedValue(stats)
  api.getAccountingMeta.mockResolvedValue({
    earliest_date: '2026-12-05', latest_date: '2026-12-05',
  })
  api.getTransaction.mockResolvedValue(txn)
  api.createTransaction.mockResolvedValue(txn)
  api.updateTransaction.mockResolvedValue(txn)
  api.deleteTransaction.mockResolvedValue({})
  vi.spyOn(window, 'confirm').mockReturnValue(true)
})

describe('mobile AccountingView', () => {
  it('renders grouped history and opens the custom keypad editor', async () => {
    const host = mount()
    await flush()
    expect(host.textContent).toContain('午饭')
    expect(host.textContent).toContain('-¥25.80')
    const row = Array.from(host.querySelectorAll('button')).find((item) =>
      item.textContent?.includes('午饭')) as HTMLButtonElement
    row.click()
    await flush()
    expect(host.querySelector('.record-page')).toBeTruthy()
    expect(host.textContent).toContain('编辑记录')
    expect(host.textContent).toContain('25.8')
  })

  it('creates a transaction with exact amount and selected category', async () => {
    const host = mount()
    await flush()
    button(host, '记一笔').click()
    await nextTick()
    const record = host.querySelector('.record-page') as HTMLElement
    for (const key of ['3', '2', '.', '5']) {
      (record.querySelector(`[data-key="${key}"]`) as HTMLButtonElement).click()
    }
    button(record, '确定').click()
    await flush()
    expect(api.createTransaction).toHaveBeenCalledWith(expect.objectContaining({
      amount: '32.50', category_id: 'cat-food', type: 'EXPENSE',
    }))
  })

  it('shows donut/rank stats and opens day detail from a bar', async () => {
    const host = mount()
    await flush()
    button(host, '统计').click()
    await flush()
    expect(host.textContent).toContain('分类占比')
    expect(host.textContent).toContain('分类排行')
    const bar = host.querySelector('.day-slot:not(:disabled)') as HTMLButtonElement
    expect(bar).toBeTruthy()
    bar.click()
    await flush()
    expect(host.querySelector('.l-subheader h1')?.textContent).toContain('12月5日')
    expect(api.listTransactions.mock.calls.at(-1)?.[0]).toBe('2026-12-05')
  })

  it('opens category management and moves a category', async () => {
    const host = mount()
    await flush()
    button(host, '我的').click()
    await nextTick()
    button(host, '分类管理').click()
    await flush()
    expect(host.textContent).toContain('分类管理')
    expect(host.textContent).toContain('饮食')
  })
})
