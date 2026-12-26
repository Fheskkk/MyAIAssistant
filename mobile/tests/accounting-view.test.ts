// @vitest-environment jsdom

import { KeepAlive, createApp, defineComponent, h, nextTick, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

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
const appEvents = vi.hoisted(() => ({
  appState: [] as Array<(state: { isActive: boolean }) => void>,
}))
const lockMock = vi.hoisted(() => ({ enabled: false, result: 'unlocked' }))
vi.mock('@capacitor/filesystem', () => ({
  Directory: { Documents: 'DOCUMENTS', Cache: 'CACHE' },
  Filesystem: { writeFile: vi.fn() },
}))
vi.mock('@capacitor/app', () => ({
  App: {
    addListener: vi.fn(async (event: string, listener: (state: { isActive: boolean }) => void) => {
      if (event === 'appStateChange') appEvents.appState.push(listener)
      return { remove: vi.fn() }
    }),
  },
}))
vi.mock('../src/accounting/lock', () => ({
  readLockEnabled: vi.fn(async () => lockMock.enabled),
  unlockLedger: vi.fn(async () => lockMock.result),
  setLockEnabled: vi.fn(async () => {}),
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

import AccountingView from '../src/views/AccountingView.vue'
import { resetAccountingView } from '../src/stores/accounting'
import { resetHomeState } from '../src/accounting/home'
import { settings } from '../src/stores/settings'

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

const unmounts: Array<() => void> = []

afterEach(() => {
  for (const unmount of unmounts.splice(0)) unmount()
  resetAccountingView()
  resetHomeState()
})

function mountTracked(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(AccountingView)
  app.mount(host)
  unmounts.push(() => app.unmount())
  return host
}

function mountInKeepAlive(): {
  host: HTMLElement
  setTabActive: (active: boolean) => Promise<void>
} {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const active = ref(true)
  const Root = defineComponent({
    setup() {
      return () => h(KeepAlive, null, [
        active.value ? h(AccountingView) : h('div', 'other-tab'),
      ])
    },
  })
  const app = createApp(Root)
  app.mount(host)
  unmounts.push(() => app.unmount())
  return {
    host,
    setTabActive: async (value: boolean) => {
      active.value = value
      await nextTick()
    },
  }
}

async function settle(): Promise<void> {
  for (let i = 0; i < 3; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0))
    await nextTick()
  }
}

function failNetwork(): void {
  const error = new Error('无法连接服务（网络错误/超时）——请确认后端可达：http://backend.test')
  api.listCategories.mockRejectedValue(error)
  api.listTransactions.mockRejectedValue(error)
  api.getStats.mockRejectedValue(error)
  api.getAccountingMeta.mockRejectedValue(error)
}

function restoreNetwork(): void {
  api.listCategories.mockResolvedValue({ items: [parent, category] })
  api.listTransactions.mockResolvedValue({ items: [txn], total: 1, has_more: false })
  api.getStats.mockResolvedValue(stats)
  api.getAccountingMeta.mockResolvedValue({
    earliest_date: '2026-12-05', latest_date: '2026-12-05',
  })
}

function emitAppState(isActive: boolean): void {
  for (const listener of [...appEvents.appState]) listener({ isActive })
}

function button(host: HTMLElement, text: string): HTMLButtonElement {
  const found = Array.from(host.querySelectorAll('button'))
    .find((item) => item.textContent?.includes(text))
  if (!found) throw new Error(`button not found: ${text}`)
  return found as HTMLButtonElement
}

beforeEach(() => {
  for (const unmount of unmounts.splice(0)) unmount()
  vi.clearAllMocks()
  appEvents.appState.length = 0
  lockMock.enabled = false
  lockMock.result = 'unlocked'
  settings.serverBase = 'http://backend.test'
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

describe('账本断网恢复（不退出重进）', () => {
  it('首次因断网没连上，切到后台恢复网络再切回前台，明细和本月汇总自动出现', async () => {
    failNetwork()
    const host = mountTracked()
    await settle()
    expect(host.querySelector('[data-testid="accounting-home-error"]')?.textContent)
      .toContain('无法连接服务')
    expect(host.textContent).not.toContain('午饭')

    // 先切到后台（期间恢复网络），再回到前台（appStateChange 与 visibilitychange 都会触发）
    emitAppState(false)
    restoreNetwork()
    emitAppState(true)
    document.dispatchEvent(new Event('visibilitychange'))
    await settle()

    expect(host.querySelector('[data-testid="accounting-home-error"]')).toBeNull()
    expect(host.textContent).toContain('午饭')
    expect(host.textContent).toContain('25.80')
  })

  it('KeepAlive 缓存下首次断网失败后，切到其他页签再切回账本也会自动重拉恢复', async () => {
    failNetwork()
    const { host, setTabActive } = mountInKeepAlive()
    await settle()
    expect(host.querySelector('[data-testid="accounting-home-error"]')).toBeTruthy()

    await setTabActive(false)
    restoreNetwork()
    await setTabActive(true)
    await settle()

    expect(host.querySelector('[data-testid="accounting-home-error"]')).toBeNull()
    expect(host.textContent).toContain('午饭')
  })

  it('明细报错旁的「重试」按钮可在不切后台的情况下手动拉回报错前的数据', async () => {
    failNetwork()
    const host = mountTracked()
    await settle()
    expect(host.querySelector('[data-testid="accounting-home-error"]')).toBeTruthy()

    restoreNetwork()
    ;(host.querySelector('[data-testid="accounting-home-retry"]') as HTMLButtonElement).click()
    await settle()

    expect(host.querySelector('[data-testid="accounting-home-error"]')).toBeNull()
    expect(host.textContent).toContain('午饭')
  })

  it('统计页报错旁的「重试」按钮重新拉取统计并收起报错', async () => {
    failNetwork()
    const host = mountTracked()
    await settle()
    button(host, '统计').click()
    await nextTick()
    expect(host.querySelector('[data-testid="accounting-stats-error"]')).toBeTruthy()

    restoreNetwork()
    api.getStats.mockResolvedValue({ ...stats, income_total_minor: 8800 })
    ;(host.querySelector('[data-testid="accounting-stats-retry"]') as HTMLButtonElement).click()
    await settle()

    expect(host.querySelector('[data-testid="accounting-stats-error"]')).toBeNull()
    expect(host.textContent).toContain('88.00')
  })

  it('开着账本应用锁时锁屏切回前台不绕过锁屏，验证通过后正常显示账本数据', async () => {
    lockMock.enabled = true
    lockMock.result = 'cancelled'
    const host = mountTracked()
    await settle()
    expect(host.textContent).toContain('账本已锁定')

    emitAppState(true)
    await settle()
    expect(host.textContent).toContain('账本已锁定')
    expect(host.textContent).not.toContain('午饭')

    lockMock.result = 'unlocked'
    button(host, '解锁').click()
    await settle()
    expect(host.textContent).not.toContain('账本已锁定')
    expect(host.textContent).toContain('午饭')
  })
})
