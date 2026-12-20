// @vitest-environment jsdom
/**
 * 账本二级页顶栏安全区回归：
 * 分类管理 / 日明细是 .ledger-root 之上的绝对定位层，绝对定位的包含块是祖先的
 * padding box，会盖住 .ledger-root 的 padding-top: var(--safe-top)。若这一层不
 * 自己补安全区，顶栏和返回按钮会压在通知栏/状态栏下、点不到。
 */

import { existsSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

// Vitest 默认不处理 CSS 模块（`?raw` 也拿到空串），样式契约直接读源文件。
const mobileRoot = existsSync(resolve(process.cwd(), 'src/style.css'))
  ? process.cwd()
  : resolve(process.cwd(), 'mobile')
const readSource = (file: string): string => readFileSync(resolve(mobileRoot, file), 'utf8')
const ledgerCss = readSource('src/accounting/ledger.css')
const globalCss = readSource('src/style.css')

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
      tag: 'release-2026.12.16', version: '0.10.0', notes: '',
      publishedAt: '2026-12-16T00:00:00Z', apkName: 'Assistant-Android-0.10.0.apk',
      apkUrl: 'https://api.github.com/repos/Fheskkk/MyAIAssistant/releases/assets/1',
      apkSize: 3314201,
    },
    hasUpdate: false, currentVersion: '0.10.0',
  })),
  downloadAndInstall: vi.fn(),
}))

import AccountingView from '../src/views/AccountingView.vue'
import { resetAccountingView } from '../src/stores/accounting'
import { resetHomeState } from '../src/accounting/home'

const parent = {
  id: 'cat-group', name: '饮食', emoji: '🍜', type: 'EXPENSE',
  parent_id: null, sort_order: 0, is_deleted: false,
}
const category = {
  id: 'cat-food', name: '餐饮', emoji: '🍲', type: 'EXPENSE',
  parent_id: 'cat-group', sort_order: 0, is_deleted: false,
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

/** 取某个选择器声明的属性块（CSS 源文本层面，不依赖 jsdom 对 env()/var() 的支持）。 */
function ruleBlock(css: string, selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const matched = new RegExp(`${escaped}\\s*\\{([^}]*)\\}`).exec(css)
  if (!matched) throw new Error(`CSS 规则缺失：${selector}`)
  return matched[1]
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

function button(host: ParentNode, text: string): HTMLButtonElement {
  const found = Array.from(host.querySelectorAll('button'))
    .find((item) => item.textContent?.includes(text))
  if (!found) throw new Error(`button not found: ${text}`)
  return found as HTMLButtonElement
}

function backButton(host: HTMLElement): HTMLButtonElement {
  const found = host.querySelector('.l-secondary-page .l-subheader button[aria-label="返回"]')
  if (!found) throw new Error('二级页缺少返回按钮')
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
  vi.spyOn(window, 'confirm').mockReturnValue(true)
})

describe('二级页顶部栏安全区样式', () => {
  it('安全区变量由系统安全区推导，未写死像素高度', () => {
    const root = ruleBlock(globalCss, ':root')
    expect(root).toContain('--safe-top: env(safe-area-inset-top, 0px)')
    expect(root).toContain('--safe-bottom: env(safe-area-inset-bottom, 0px)')
  })

  it('绝对定位的二级页自己补顶部安全区，且不叠加祖先 padding', () => {
    const secondary = ruleBlock(ledgerCss, '.l-secondary-page')
    expect(secondary).toContain('position: absolute')
    expect(secondary).toContain('inset: 0')
    expect(secondary).toContain('padding-top: var(--safe-top)')
    expect(secondary).toContain('padding-bottom: var(--safe-bottom)')
    // 祖先仍是流内页面的唯一安全区来源，二级页不是它的子层叠加
    expect(ruleBlock(ledgerCss, '.ledger-root')).toContain('padding-top: var(--safe-top)')
  })

  it('返回按钮保持 40dp 可点尺寸，不被安全区压扁', () => {
    const iconBtn = ruleBlock(ledgerCss, '.l-icon-btn')
    expect(iconBtn).toContain('width: 40px')
    expect(iconBtn).toContain('height: 40px')
  })
})

describe('二级页返回按钮可点', () => {
  it('分类管理：返回按钮位于带安全区的二级页层内，点击回到「我的」', async () => {
    const host = mount()
    await flush()
    button(host, '我的').click()
    await nextTick()
    button(host, '分类管理').click()
    await flush()

    const layer = host.querySelector('.l-secondary-page')
    expect(layer).toBeTruthy()
    expect(host.querySelector('.l-secondary-page .l-subheader h1')?.textContent).toContain('分类管理')
    expect(backButton(host).closest('.l-secondary-page')).toBe(layer)

    backButton(host).click()
    await flush()
    expect(host.querySelector('.l-secondary-page')).toBeNull()
    expect(button(host, '分类管理')).toBeTruthy()
  })

  it('日明细：同一套二级页模式，返回按钮可点回到统计', async () => {
    const host = mount()
    await flush()
    button(host, '统计').click()
    await flush()
    const bar = host.querySelector('.day-slot:not(:disabled)') as HTMLButtonElement
    expect(bar).toBeTruthy()
    bar.click()
    await flush()

    expect(host.querySelector('.l-secondary-page .l-subheader h1')?.textContent).toContain('12月5日')
    backButton(host).click()
    await flush()
    expect(host.querySelector('.l-secondary-page')).toBeNull()
    expect(host.textContent).toContain('分类占比')
  })
})
