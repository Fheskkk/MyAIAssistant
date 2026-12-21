// @vitest-environment jsdom

/**
 * 「我的 → 安排」只读覆盖层：
 * - 打开时只发一次 GET 总览，按今天 / 接下来 / 已完成三区展示时间、标题、状态与计划层级；
 * - 已完成默认折叠为「已完成（N）」，展开只看本地状态、不发请求；
 * - 加载 / 空 / 失败三态齐全，失败可重试且不用空列表冒充；
 * - 刷新、回前台（visibilitychange）刷新、请求竞态与卸载保护；
 * - 返回按钮与系统返回键都关闭覆盖层；空态「去对话」只发 go-chat；
 * - 严格只读：没有输入框与写操作按钮，所有请求都是 GET。
 */
import { createApp, h, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ apiRequest: vi.fn() }))

vi.mock('../src/api/client', () => ({
  apiRequest: api.apiRequest,
  ApiError: class ApiError extends Error {
    readonly kind: string
    readonly status: number
    readonly code: string
    readonly detail: string

    constructor(kind: string, status: number, message: string, code = '', detail = '') {
      super(message)
      this.name = 'ApiError'
      this.kind = kind
      this.status = status
      this.code = code
      this.detail = detail
    }
  },
}))

const back = vi.hoisted(() => ({
  handler: null as null | (() => void),
  removed: 0,
}))

vi.mock('@capacitor/app', () => ({
  App: {
    addListener: vi.fn(async (_event: string, handler: () => void) => {
      back.handler = handler
      return { remove: vi.fn(async () => { back.removed += 1 }) }
    }),
  },
}))

import IntentionsView from '../src/views/IntentionsView.vue'
import { intentionsFailureText } from '../src/api/intentions'

interface FixtureItem {
  id: string
  title: string
  status: string
  horizon: string
  due_at: string | null
  due_text: string | null
  recur: string | null
  exec_mode: string | null
  fired: boolean
  parent_id: string | null
  created_ts: string
}

interface FixtureOverview {
  generated_at: string
  timezone: string
  today: string
  limit: number
  sections: { today: FixtureItem[]; upcoming: FixtureItem[]; done: FixtureItem[] }
  totals: { today: number; upcoming: number; done: number }
  truncated: { today: boolean; upcoming: boolean; done: boolean }
}

function item(id: string, title: string, overrides: Partial<FixtureItem> = {}): FixtureItem {
  return {
    id,
    title,
    status: 'open',
    horizon: 'today',
    due_at: null,
    due_text: null,
    recur: null,
    exec_mode: null,
    fired: false,
    parent_id: null,
    created_ts: '2026-12-21T08:00:00+08:00',
    ...overrides,
  }
}

function overviewPayload(): FixtureOverview {
  return {
    generated_at: '2026-12-21T10:24:00+08:00',
    timezone: 'Asia/Shanghai',
    today: '2026-12-21',
    limit: 50,
    sections: {
      today: [
        item('int_milk', '买牛奶', {
          due_at: '2026-12-21T18:00:00+08:00',
          due_text: '今天下班',
        }),
        item('int_book', '读一章书', {
          horizon: 'week',
          due_at: '2026-12-21T20:30:00+08:00',
          recur: 'daily',
          exec_mode: 'llm',
          fired: true,
        }),
        item('int_report', '写周报', { horizon: 'today' }),
      ],
      upcoming: [
        item('int_utilities', '交水电费', {
          horizon: 'week',
          due_at: '2026-12-25T09:00:00+08:00',
        }),
        item('int_rent', '交房租', {
          horizon: 'week',
          due_at: '2026-12-20T09:00:00+08:00',
        }),
        item('int_health', '年度体检', { horizon: 'year' }),
      ],
      done: [
        item('int_lamp', '修台灯', {
          status: 'done',
          horizon: 'week',
          due_at: '2026-12-19T10:00:00+08:00',
        }),
        item('int_cancel', '退订会员', { status: 'cancelled', horizon: 'today' }),
      ],
    },
    totals: { today: 3, upcoming: 3, done: 2 },
    truncated: { today: false, upcoming: false, done: false },
  }
}

function emptyOverview(): FixtureOverview {
  return {
    ...overviewPayload(),
    sections: { today: [], upcoming: [], done: [] },
    totals: { today: 0, upcoming: 0, done: 0 },
  }
}

function deferred<T>(): {
  promise: Promise<T>
  resolve: (value: T) => void
  reject: (reason: unknown) => void
} {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await nextTick()
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await nextTick()
}

interface Mounted {
  host: HTMLElement
  closes: () => number
  goChats: () => number
  unmount: () => void
}

const mountedApps: Mounted[] = []

function mount(): Mounted {
  document.body.innerHTML = ''
  const host = document.createElement('div')
  document.body.appendChild(host)
  let closeCount = 0
  let goChatCount = 0
  const app = createApp({
    render: () => h(IntentionsView as never, {
      onClose: () => { closeCount += 1 },
      onGoChat: () => { goChatCount += 1 },
    }),
  })
  app.mount(host)
  const mounted: Mounted = {
    host,
    closes: () => closeCount,
    goChats: () => goChatCount,
    unmount: () => app.unmount(),
  }
  mountedApps.push(mounted)
  return mounted
}

function section(host: HTMLElement, key: 'today' | 'upcoming' | 'done'): HTMLElement {
  const node = host.querySelector<HTMLElement>(`[data-testid="intentions-section-${key}"]`)
  if (!node) throw new Error(`section ${key} not found`)
  return node
}

function sectionRows(host: HTMLElement, key: 'today' | 'upcoming' | 'done'): HTMLElement[] {
  return [...section(host, key).querySelectorAll<HTMLElement>('[data-testid="intention-row"]')]
}

function rowTexts(row: HTMLElement): { time: string; title: string; status: string; source: string } {
  const text = (id: string): string => (
    row.querySelector(`[data-testid="${id}"]`)?.textContent?.trim() ?? ''
  )
  return {
    time: text('intention-time'),
    title: text('intention-title'),
    status: text('intention-status'),
    source: text('intention-source'),
  }
}

function byTestId<T extends HTMLElement = HTMLElement>(host: HTMLElement, testId: string): T {
  const node = host.querySelector<T>(`[data-testid="${testId}"]`)
  if (!node) throw new Error(`element ${testId} not found`)
  return node
}

function setVisibility(state: DocumentVisibilityState): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
}

beforeEach(() => {
  api.apiRequest.mockReset()
  api.apiRequest.mockResolvedValue(overviewPayload())
  back.handler = null
  back.removed = 0
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date('2026-12-21T10:00:00+08:00'))
})

afterEach(() => {
  for (const mounted of mountedApps.splice(0)) mounted.unmount()
  document.body.innerHTML = ''
  delete (document as unknown as { visibilityState?: unknown }).visibilityState
  vi.useRealTimers()
})

describe('IntentionsView 只读覆盖层', () => {
  it('打开时只发一次 GET 总览，渲染今天/接下来与折叠的已完成', async () => {
    const { host } = mount()
    await flush()

    const page = byTestId(host, 'intentions-page')
    expect(page.getAttribute('role')).toBe('dialog')
    expect(page.getAttribute('aria-label')).toBe('安排')
    expect(host.querySelector('.intentions-title')?.textContent).toBe('安排')
    expect(host.textContent).toContain('AI 排好的待办与日程，你只查看；要改就在对话里说。')

    expect(api.apiRequest).toHaveBeenCalledTimes(1)
    expect(api.apiRequest).toHaveBeenCalledWith('GET', 'intentions/overview?limit=50')

    expect(sectionRows(host, 'today').map(rowTexts)).toEqual([
      { time: '18:00', title: '买牛奶', status: '待办', source: '今日' },
      { time: '20:30', title: '读一章书', status: '已提醒', source: '本周 · 重复 · 定时任务' },
      { time: '—', title: '写周报', status: '待办', source: '今日' },
    ])
    expect(sectionRows(host, 'upcoming').map(rowTexts)).toEqual([
      { time: '12-25', title: '交水电费', status: '待办', source: '本周' },
      { time: '已过期', title: '交房租', status: '待办', source: '本周' },
      { time: '—', title: '年度体检', status: '待办', source: '今年目标' },
    ])
    expect(sectionRows(host, 'upcoming')[1]?.classList.contains('is-overdue')).toBe(true)

    const toggle = byTestId(host, 'intentions-done-toggle')
    expect(toggle.textContent?.trim()).toContain('已完成（2）')
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    expect(sectionRows(host, 'done')).toHaveLength(0)
  })

  it('展开已完成显示已完成与已取消条目，收起/展开都不发新请求', async () => {
    const { host } = mount()
    await flush()

    const toggle = byTestId(host, 'intentions-done-toggle')
    toggle.click()
    await flush()

    expect(toggle.getAttribute('aria-expanded')).toBe('true')
    expect(sectionRows(host, 'done').map(rowTexts)).toEqual([
      { time: '12-19', title: '修台灯', status: '已完成', source: '本周' },
      { time: '—', title: '退订会员', status: '已取消', source: '今日' },
    ])
    expect(api.apiRequest).toHaveBeenCalledTimes(1)

    toggle.click()
    await flush()
    expect(sectionRows(host, 'done')).toHaveLength(0)
    expect(api.apiRequest).toHaveBeenCalledTimes(1)
  })

  it('首次加载显示「正在读取安排…」且刷新按钮禁用为「刷新中…」，不提前显示空态', async () => {
    const pending = deferred<FixtureOverview>()
    api.apiRequest.mockImplementationOnce(() => pending.promise)
    const { host } = mount()
    await flush()

    expect(byTestId(host, 'intentions-loading').textContent).toContain('正在读取安排…')
    expect(host.querySelector('[data-testid="intentions-empty"]')).toBeNull()
    const refresh = byTestId<HTMLButtonElement>(host, 'intentions-refresh')
    expect(refresh.disabled).toBe(true)
    expect(refresh.textContent?.trim()).toBe('刷新中…')

    pending.resolve(overviewPayload())
    await flush()
    expect(host.querySelector('[data-testid="intentions-loading"]')).toBeNull()
    expect(sectionRows(host, 'today')).toHaveLength(3)
    expect(refresh.disabled).toBe(false)
    expect(refresh.textContent?.trim()).toBe('刷新')
  })

  it('空态给出说明与「去对话」按钮，点击只发出 go-chat', async () => {
    api.apiRequest.mockResolvedValue(emptyOverview())
    const mounted = mount()
    await flush()

    const empty = byTestId(mounted.host, 'intentions-empty')
    expect(empty.textContent).toContain('AI 还没有给你安排待办或日程。在对话里说一句就会出现在这里。')
    expect(mounted.host.querySelector('[data-testid="intentions-error"]')).toBeNull()

    byTestId<HTMLButtonElement>(mounted.host, 'intentions-go-chat').click()
    await flush()
    expect(mounted.goChats()).toBe(1)
    expect(mounted.closes()).toBe(0)
  })

  it('加载失败显示失败文案与重试，不装成空列表；重试中留在失败框显示「重试中…」，成功后恢复', async () => {
    const failure = Object.assign(new Error('无法连接服务（网络错误/超时）——请确认后端可达：http://10.0.0.2:8800'), {
      kind: 'network', status: 0, code: '', detail: '',
    })
    api.apiRequest.mockRejectedValueOnce(failure)
    const { host } = mount()
    await flush()

    const error = byTestId(host, 'intentions-error')
    expect(error.textContent).toContain('安排读取失败，请确认后端可达后重试。')
    expect(error.textContent).toContain('无法连接服务')
    expect(host.querySelector('[data-testid="intentions-empty"]')).toBeNull()
    expect(host.querySelector('[data-testid="intentions-section-today"]')).toBeNull()

    const retryPayload = deferred<FixtureOverview>()
    api.apiRequest.mockImplementationOnce(() => retryPayload.promise)
    byTestId<HTMLButtonElement>(host, 'intentions-retry').click()
    await flush()
    // 重试中仍显示失败框（不被加载态替换），按钮禁用并显示「重试中…」
    expect(byTestId(host, 'intentions-error')).toBeTruthy()
    expect(host.querySelector('[data-testid="intentions-loading"]')).toBeNull()
    const retry = byTestId<HTMLButtonElement>(host, 'intentions-retry')
    expect(retry.disabled).toBe(true)
    expect(retry.textContent?.trim()).toBe('重试中…')
    expect(byTestId<HTMLButtonElement>(host, 'intentions-refresh').textContent?.trim()).toBe('刷新中…')

    retryPayload.resolve(overviewPayload())
    await flush()
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
    expect(sectionRows(host, 'today')).toHaveLength(3)
    expect(api.apiRequest).toHaveBeenCalledTimes(2)
  })

  it('已有数据后刷新失败切到失败态，不保留旧列表也不显示空态', async () => {
    const { host } = mount()
    await flush()
    expect(sectionRows(host, 'today')).toHaveLength(3)

    api.apiRequest.mockRejectedValueOnce(Object.assign(new Error('请求失败（HTTP 503）：意图投影不可用'), {
      kind: 'http', status: 503, code: 'state_unreadable', detail: '',
    }))
    byTestId<HTMLButtonElement>(host, 'intentions-refresh').click()
    await flush()

    expect(byTestId(host, 'intentions-error').textContent)
      .toContain('安排读取失败，请确认后端可达后重试。')
    expect(host.textContent).not.toContain('买牛奶')
    expect(host.querySelector('[data-testid="intentions-empty"]')).toBeNull()
  })

  it('点刷新再次请求并更新列表，请求中按钮显示「刷新中…」', async () => {
    const { host } = mount()
    await flush()

    const next = deferred<FixtureOverview>()
    api.apiRequest.mockImplementationOnce(() => next.promise)
    const refresh = byTestId<HTMLButtonElement>(host, 'intentions-refresh')
    refresh.click()
    await flush()
    expect(api.apiRequest).toHaveBeenCalledTimes(2)
    expect(refresh.disabled).toBe(true)
    expect(refresh.textContent?.trim()).toBe('刷新中…')
    // 刷新期间保留上次数据
    expect(sectionRows(host, 'today')).toHaveLength(3)

    const updated = overviewPayload()
    updated.sections.today[0].title = '买燕麦奶'
    next.resolve(updated)
    await flush()
    expect(refresh.disabled).toBe(false)
    expect(refresh.textContent?.trim()).toBe('刷新')
    expect(sectionRows(host, 'today')[0]?.textContent).toContain('买燕麦奶')
  })

  it('从后台回到前台（可见）时刷新一次，不可见时不刷新', async () => {
    const { host } = mount()
    await flush()
    expect(api.apiRequest).toHaveBeenCalledTimes(1)

    setVisibility('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    await flush()
    expect(api.apiRequest).toHaveBeenCalledTimes(1)

    setVisibility('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    await flush()
    expect(api.apiRequest).toHaveBeenCalledTimes(2)
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
  })

  it('请求竞态：先发出的旧响应不覆盖后发出的新响应', async () => {
    const { host } = mount()
    await flush()

    const slow = deferred<FixtureOverview>()
    const fast = deferred<FixtureOverview>()
    api.apiRequest
      .mockImplementationOnce(() => slow.promise)
      .mockImplementationOnce(() => fast.promise)

    byTestId<HTMLButtonElement>(host, 'intentions-refresh').click()
    await flush()
    setVisibility('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    await flush()
    expect(api.apiRequest).toHaveBeenCalledTimes(3)

    const newer = overviewPayload()
    newer.sections.today = [item('int_new', '新的安排')]
    fast.resolve(newer)
    await flush()
    expect(host.textContent).toContain('新的安排')

    const older = overviewPayload()
    older.sections.today = [item('int_old', '旧的安排')]
    slow.resolve(older)
    await flush()
    expect(host.textContent).toContain('新的安排')
    expect(host.textContent).not.toContain('旧的安排')
    expect(byTestId<HTMLButtonElement>(host, 'intentions-refresh').disabled).toBe(false)
  })

  it('卸载后移除可见监听与系统返回键监听，迟到响应不写状态也不报错', async () => {
    const pending = deferred<FixtureOverview>()
    api.apiRequest.mockImplementationOnce(() => pending.promise)
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const mounted = mount()
    await flush()

    mounted.unmount()
    mountedApps.splice(mountedApps.indexOf(mounted), 1)
    document.dispatchEvent(new Event('visibilitychange'))
    await flush()
    expect(api.apiRequest).toHaveBeenCalledTimes(1)
    expect(back.removed).toBe(1)

    pending.resolve(overviewPayload())
    await flush()
    expect(errorSpy).not.toHaveBeenCalled()
    errorSpy.mockRestore()
  })

  it('返回箭头与系统返回键都只关闭覆盖层', async () => {
    const mounted = mount()
    await flush()

    byTestId<HTMLButtonElement>(mounted.host, 'intentions-back').click()
    await flush()
    expect(mounted.closes()).toBe(1)

    back.handler?.()
    await flush()
    expect(mounted.closes()).toBe(2)
  })

  it('分区被截断时末尾提示「仅显示最近 N 条」', async () => {
    const payload = overviewPayload()
    payload.limit = 2
    payload.sections.today = payload.sections.today.slice(0, 2)
    payload.totals.today = 9
    payload.truncated.today = true
    api.apiRequest.mockResolvedValue(payload)
    const { host } = mount()
    await flush()

    expect(byTestId(host, 'intentions-truncated-today').textContent?.trim()).toBe('仅显示最近 2 条')
    expect(host.querySelector('[data-testid="intentions-truncated-upcoming"]')).toBeNull()
  })

  it('缺 totals/truncated/limit 的响应按本区条数与请求值降级，不崩也不显示 0', async () => {
    api.apiRequest.mockResolvedValue({
      generated_at: '2026-12-21T10:24:00+08:00',
      today: '2026-12-21',
      sections: {
        today: [item('int_milk', '买牛奶', { due_at: '2026-12-21T18:00:00+08:00' })],
        done: [item('int_lamp', '修台灯', { status: 'done' }), item('int_cancel', '退订会员', { status: 'cancelled' })],
      },
    })
    const { host } = mount()
    await flush()

    expect(sectionRows(host, 'today').map(rowTexts)).toEqual([
      { time: '18:00', title: '买牛奶', status: '待办', source: '今日' },
    ])
    expect(byTestId(host, 'intentions-done-toggle').textContent?.trim()).toContain('已完成（2）')
  })

  it('畸形响应（顶层/分区不是数组或缺少 sections）进入失败态，不伪装空数据', async () => {
    for (const bad of [
      null,
      [],
      {},
      { sections: null },
      { sections: { today: null, upcoming: [], done: [] } },
      { sections: { today: [], upcoming: 'bad', done: [] } },
    ]) {
      api.apiRequest.mockResolvedValueOnce(bad)
      const { host } = mount()
      await flush()
      expect(byTestId(host, 'intentions-error').textContent).toContain('安排')
      expect(host.querySelector('[data-testid="intentions-empty"]')).toBeNull()
      expect(host.querySelector('[data-testid="intention-row"]')).toBeNull()
    }
  })

  it('硬性只读：没有输入框与写操作按钮，行不可点，所有请求都是 GET', async () => {
    const { host } = mount()
    await flush()
    byTestId<HTMLButtonElement>(host, 'intentions-done-toggle').click()
    await flush()

    expect(host.querySelectorAll('input, textarea, select, [contenteditable="true"]')).toHaveLength(0)

    const interactive = [...host.querySelectorAll<HTMLElement>('button, a')]
    expect(interactive.length).toBeGreaterThan(0)
    for (const element of interactive) {
      const label = element.textContent?.trim() ?? ''
      const isBack = element.getAttribute('aria-label') === '返回' && label === '←'
      expect(isBack || /^(刷新|刷新中…|重试|重试中…|去对话|已完成（\d+）[▾▸]?)$/.test(label)).toBe(true)
    }

    const rows = [...host.querySelectorAll<HTMLElement>('[data-testid="intention-row"]')]
    expect(rows.length).toBeGreaterThan(0)
    for (const row of rows) {
      expect(row.tagName).toBe('LI')
      expect(row.getAttribute('role')).toBeNull()
      expect(row.getAttribute('tabindex')).toBeNull()
      expect(row.querySelector('button, a')).toBeNull()
    }

    expect(api.apiRequest.mock.calls.length).toBeGreaterThan(0)
    for (const [method] of api.apiRequest.mock.calls) {
      expect(method).toBe('GET')
    }
  })
})

describe('intentionsFailureText 错误分级', () => {
  it('401 auth 引导去设置更新令牌，不暴露英文错误码', () => {
    expect(intentionsFailureText({
      kind: 'auth',
      status: 401,
      code: 'unauthorized',
      message: '访问令牌无效或缺失（401），请在设置中更新令牌',
      detail: '',
    })).toBe('访问令牌无效或缺失，请到设置中更新令牌。')
  })

  it('state_unreadable 没有 detail 时按错误码兜底，有 detail 时优先展示服务端说明', () => {
    expect(intentionsFailureText({
      kind: 'http',
      status: 503,
      code: 'state_unreadable',
      message: '请求失败（HTTP 503）',
      detail: '',
    })).toBe('服务端暂时读不到安排，请稍后重试。')
    expect(intentionsFailureText({
      kind: 'http',
      status: 503,
      code: 'state_unreadable',
      message: '请求失败（HTTP 503）：安排状态暂不可用',
      detail: '安排状态暂不可用',
    })).toBe('安排状态暂不可用')
  })

  it('network / server-config 保留 api/client 的原始说明（含服务地址或配置提示）', () => {
    expect(intentionsFailureText({
      kind: 'network',
      status: 0,
      code: '',
      message: '无法连接服务（网络错误/超时）——请确认后端可达：http://10.0.0.2:8800',
      detail: '',
    })).toBe('无法连接服务（网络错误/超时）——请确认后端可达：http://10.0.0.2:8800')
    expect(intentionsFailureText({
      kind: 'server-config',
      status: 503,
      code: 'token_not_configured',
      message: '服务端未配置访问令牌（ASSISTANT_API_TOKEN），请先在服务端 .env 配置',
      detail: '',
    })).toBe('服务端未配置访问令牌（ASSISTANT_API_TOKEN），请先在服务端 .env 配置')
  })

  it('无可展示信息时返回空串，由视图统一失败文案兜底', () => {
    expect(intentionsFailureText(null)).toBe('')
    expect(intentionsFailureText({})).toBe('')
  })
})
