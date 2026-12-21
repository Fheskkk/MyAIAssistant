import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('vue-router', () => ({
  RouterLink: {
    props: ['to'],
    template: '<a :data-to="to"><slot /></a>',
  },
}))

const client = vi.hoisted(() => ({ apiRequest: vi.fn() }))

vi.mock('../src/api/client', () => ({
  apiRequest: client.apiRequest,
  ApiError: class ApiError extends Error {
    readonly kind: 'http' | 'network'
    readonly status: number
    readonly detail?: unknown

    constructor(kind: 'http' | 'network', status: number, message: string, detail?: unknown) {
      super(message)
      this.name = 'ApiError'
      this.kind = kind
      this.status = status
      this.detail = detail
    }
  },
}))

import AppSidebar from '../src/components/AppSidebar.vue'
import { connectionState } from '../src/stores/connection'
import { connectionEpoch } from '../src/stores/connectionEpoch'
import IntentionsView from '../src/views/IntentionsView.vue'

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

interface FixtureZoneCounts {
  today: number
  upcoming: number
  done: number
}

interface FixtureOverview {
  generated_at: string
  timezone: string
  today: string
  limit: number
  sections: { today: FixtureItem[]; upcoming: FixtureItem[]; done: FixtureItem[] }
  totals: FixtureZoneCounts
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

const apps: Array<ReturnType<typeof createApp>> = []

function mount(component: unknown, props?: Record<string, unknown>): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(component as never, props)
  app.mount(host)
  apps.push(app)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 16; index += 1) await Promise.resolve()
  await nextTick()
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
  await nextTick()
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

function buttonByTestId(host: HTMLElement, testId: string): HTMLButtonElement {
  const button = host.querySelector<HTMLButtonElement>(`[data-testid="${testId}"]`)
  if (!button) throw new Error(`button ${testId} not found`)
  return button
}

function setVisibility(state: DocumentVisibilityState): void {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
}

beforeEach(() => {
  client.apiRequest.mockReset()
  client.apiRequest.mockResolvedValue(overviewPayload())
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date('2026-12-21T10:00:00+08:00'))
  connectionState.value = 'connected'
  connectionEpoch.value = 0
})

afterEach(() => {
  for (const app of apps.splice(0)) app.unmount()
  document.body.innerHTML = ''
  delete (document as unknown as { visibilityState?: unknown }).visibilityState
  vi.useRealTimers()
  connectionState.value = 'unconfigured'
  connectionEpoch.value = 0
})

describe('安排页（只读）', () => {
  it('页头标题、说明与更新时间齐全，只发一次 GET 总览请求', async () => {
    const host = mount(IntentionsView)
    await flush()

    expect(host.querySelector('.page-title')?.textContent).toBe('安排')
    expect(host.textContent).toContain('AI 排好的待办与日程，你只查看；要改就在对话里说。')
    expect(host.querySelector('[data-testid="intentions-updated"]')?.textContent?.trim())
      .toBe('10:24 更新')
    expect(client.apiRequest).toHaveBeenCalledTimes(1)
    expect(client.apiRequest).toHaveBeenCalledWith('GET', 'intentions/overview?limit=50')
  })

  it('今天与接下来两区按行展示时间、标题、状态徽标与计划层级标签', async () => {
    const host = mount(IntentionsView)
    await flush()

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
    // 月目标标签与逾期弱化
    expect(sectionRows(host, 'upcoming')[1]?.classList.contains('is-overdue')).toBe(true)
    expect(sectionRows(host, 'upcoming')[0]?.classList.contains('is-overdue')).toBe(false)
    expect(sectionRows(host, 'upcoming')[0]?.querySelector('[data-testid="intention-time"]')?.getAttribute('title'))
      .toBeNull()
    expect(sectionRows(host, 'today')[0]?.querySelector('[data-testid="intention-time"]')?.getAttribute('title'))
      .toBe('今天下班')
  })

  it('已完成分区默认折叠为「已完成（N）」，展开/收起只看本地状态、不发请求', async () => {
    const host = mount(IntentionsView)
    await flush()

    const toggle = buttonByTestId(host, 'intentions-done-toggle')
    expect(toggle.textContent?.trim()).toContain('已完成（2）')
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    expect(sectionRows(host, 'done')).toHaveLength(0)
    expect(host.textContent).not.toContain('修台灯')

    toggle.click()
    await flush()
    expect(toggle.getAttribute('aria-expanded')).toBe('true')
    expect(sectionRows(host, 'done').map(rowTexts)).toEqual([
      { time: '12-19', title: '修台灯', status: '已完成', source: '本周' },
      { time: '—', title: '退订会员', status: '已取消', source: '今日' },
    ])
    // 已完成条目即使截止时间已过也不算「已过期」
    expect(sectionRows(host, 'done')[0]?.classList.contains('is-overdue')).toBe(false)
    expect(client.apiRequest).toHaveBeenCalledTimes(1)

    toggle.click()
    await flush()
    expect(sectionRows(host, 'done')).toHaveLength(0)
    expect(client.apiRequest).toHaveBeenCalledTimes(1)
  })

  it('首次加载显示骨架与「正在读取安排…」，不提前显示空态', async () => {
    const pending = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => pending.promise)
    const host = mount(IntentionsView)
    await flush()

    const loading = host.querySelector('[data-testid="intentions-loading"]')
    expect(loading?.textContent).toContain('正在读取安排…')
    expect(host.querySelector('.loading-skeleton-line')).toBeTruthy()
    expect(host.querySelector('[data-testid="intentions-empty"]')).toBeNull()
    expect(buttonByTestId(host, 'intentions-refresh').disabled).toBe(true)
    expect(buttonByTestId(host, 'intentions-refresh').textContent?.trim()).toBe('刷新中…')

    pending.resolve(overviewPayload())
    await flush()
    expect(host.querySelector('[data-testid="intentions-loading"]')).toBeNull()
    expect(sectionRows(host, 'today')).toHaveLength(3)
  })

  it('空态给出说明与「去对话」入口（只跳转 /）', async () => {
    client.apiRequest.mockResolvedValue(emptyOverview())
    const host = mount(IntentionsView)
    await flush()

    const empty = host.querySelector('[data-testid="intentions-empty"]')
    expect(empty?.textContent).toContain('AI 还没有给你安排待办或日程。在对话里说一句就会出现在这里。')
    const goChat = host.querySelector('[data-testid="intentions-go-chat"]')
    expect(goChat?.textContent?.trim()).toBe('去对话')
    expect(goChat?.getAttribute('data-to')).toBe('/')
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
  })

  it('加载失败显示失败态与重试，不显示空列表冒充空数据；重试中留在失败框显示「重试中…」，成功后恢复', async () => {
    client.apiRequest.mockRejectedValueOnce(
      new Error('无法连接服务（网络错误）——请确认后端可达：http://127.0.0.1:8800'),
    )
    const host = mount(IntentionsView)
    await flush()

    const error = host.querySelector('[data-testid="intentions-error"]')
    expect(error?.textContent).toContain('安排读取失败，请确认后端可达后重试。')
    expect(error?.textContent).toContain('无法连接服务')
    expect(host.querySelector('[data-testid="intentions-empty"]')).toBeNull()
    expect(host.querySelector('[data-testid="intentions-section-today"]')).toBeNull()

    const retryPayload = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => retryPayload.promise)
    buttonByTestId(host, 'intentions-retry').click()
    await flush()
    // 重试中仍显示失败框（不被骨架屏替换），按钮禁用并显示「重试中…」
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="intentions-loading"]')).toBeNull()
    const retry = buttonByTestId(host, 'intentions-retry')
    expect(retry.disabled).toBe(true)
    expect(retry.textContent?.trim()).toBe('重试中…')
    expect(buttonByTestId(host, 'intentions-refresh').textContent?.trim()).toBe('刷新中…')

    retryPayload.resolve(overviewPayload())
    await flush()
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
    expect(sectionRows(host, 'today')).toHaveLength(3)
    expect(client.apiRequest).toHaveBeenCalledTimes(2)
  })

  it('响应结构异常（顶层非对象 / 缺 sections / 分区非数组 / 条目畸形）进入失败态，不伪装成空数据', async () => {
    const cases: Array<[string, unknown, string]> = [
      ['响应为 null', null, '响应不是对象'],
      ['响应为数组', [], '响应不是对象'],
      ['缺少 sections', { generated_at: '2026-12-21T10:24:00+08:00', today: '2026-12-21' }, '响应缺少 sections'],
      ['sections 为 null', { sections: null }, '响应缺少 sections'],
      ['sections.today 非数组', { sections: { today: null, upcoming: [], done: [] } }, '「今天」分区不是数组'],
      ['sections.upcoming 非数组', { sections: { today: [], upcoming: 'x', done: [] } }, '「接下来」分区不是数组'],
      ['sections.done 缺失', { sections: { today: [], upcoming: [] } }, '「已完成」分区不是数组'],
      ['条目不是对象', { sections: { today: [null], upcoming: [], done: [] } }, '条目不是对象'],
      ['条目缺少 id', { sections: { today: [{ title: '无编号' }], upcoming: [], done: [] } }, '条目缺少 id'],
    ]
    for (const [label, payload, detail] of cases) {
      client.apiRequest.mockReset()
      client.apiRequest.mockResolvedValue(payload)
      for (const app of apps.splice(0)) app.unmount()
      document.body.innerHTML = ''
      const host = mount(IntentionsView)
      await flush()
      const error = host.querySelector('[data-testid="intentions-error"]')
      expect(error, `${label} 未进入失败态`).not.toBeNull()
      expect(error?.textContent, label).toContain('安排读取失败，请确认后端可达后重试。')
      expect(error?.textContent, label).toContain(detail)
      expect(host.querySelector('[data-testid="intentions-empty"]'), label).toBeNull()
      expect(host.querySelector('[data-testid="intentions-section-today"]'), label).toBeNull()
      expect(host.querySelector('[data-testid="intentions-loading"]'), label).toBeNull()
    }
  })

  it('缺 totals/truncated/limit 的合法响应按分区条数与请求值降级，不崩也不显示 0', async () => {
    client.apiRequest.mockResolvedValue({
      generated_at: '2026-12-21T10:24:00+08:00',
      today: '2026-12-21',
      sections: {
        today: [item('int_milk', '买牛奶', { due_at: '2026-12-21T18:00:00+08:00' })],
        upcoming: [],
        done: [
          item('int_lamp', '修台灯', { status: 'done', horizon: 'week' }),
          item('int_cancel', '退订会员', { status: 'cancelled', horizon: 'today' }),
        ],
      },
    })
    const host = mount(IntentionsView)
    await flush()

    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
    expect(sectionRows(host, 'today').map(rowTexts)).toEqual([
      { time: '18:00', title: '买牛奶', status: '待办', source: '今日' },
    ])
    expect(buttonByTestId(host, 'intentions-done-toggle').textContent?.trim()).toContain('已完成（2）')
  })

  it('切换后端代次：先清空旧后端数据与展开状态，新响应到达前只显示加载态', async () => {
    const host = mount(IntentionsView)
    await flush()
    expect(sectionRows(host, 'today')).toHaveLength(3)
    buttonByTestId(host, 'intentions-done-toggle').click()
    await flush()

    const next = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => next.promise)
    connectionEpoch.value += 1
    await flush()
    expect(client.apiRequest).toHaveBeenCalledTimes(2)

    expect(host.textContent).not.toContain('买牛奶')
    expect(host.querySelector('[data-testid="intentions-loading"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()

    const fresh = overviewPayload()
    fresh.sections.today = [item('int_new', '新后端安排')]
    next.resolve(fresh)
    await flush()
    expect(buttonByTestId(host, 'intentions-done-toggle').getAttribute('aria-expanded')).toBe('false')
    expect(sectionRows(host, 'today').map(rowTexts)).toEqual([
      { time: '—', title: '新后端安排', status: '待办', source: '今日' },
    ])
  })

  it('切换后端代次：旧请求的成功响应被丢弃，新请求生效', async () => {
    const oldRequest = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => oldRequest.promise)
    const host = mount(IntentionsView)
    await flush()

    const newRequest = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => newRequest.promise)
    connectionEpoch.value += 1
    await flush()
    expect(client.apiRequest).toHaveBeenCalledTimes(2)

    const stale = overviewPayload()
    stale.sections.today = [item('int_old', '旧后端条目')]
    oldRequest.resolve(stale)
    await flush()
    expect(host.textContent).not.toContain('旧后端条目')
    expect(host.querySelector('[data-testid="intentions-loading"]')).toBeTruthy()

    const fresh = overviewPayload()
    fresh.sections.today = [item('int_new', '新后端条目')]
    newRequest.resolve(fresh)
    await flush()
    expect(sectionRows(host, 'today')[0]?.textContent).toContain('新后端条目')
    expect(host.textContent).not.toContain('旧后端条目')
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
  })

  it('切换后端代次：旧请求的失败被丢弃，不把新后端页打成失败态', async () => {
    const oldRequest = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => oldRequest.promise)
    const host = mount(IntentionsView)
    await flush()

    const newRequest = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => newRequest.promise)
    connectionEpoch.value += 1
    await flush()

    oldRequest.reject(new Error('旧后端不可达'))
    await flush()
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
    expect(host.querySelector('[data-testid="intentions-loading"]')).toBeTruthy()

    const fresh = overviewPayload()
    fresh.sections.today = [item('int_new', '新后端条目')]
    newRequest.resolve(fresh)
    await flush()
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
    expect(sectionRows(host, 'today')[0]?.textContent).toContain('新后端条目')
    expect(host.textContent).not.toContain('旧后端不可达')
  })

  it('已有数据后刷新失败切到失败态，不保留旧列表也不显示空态', async () => {
    const host = mount(IntentionsView)
    await flush()
    expect(sectionRows(host, 'today')).toHaveLength(3)

    client.apiRequest.mockRejectedValueOnce(new Error('请求失败（HTTP 503）：意图投影不可用'))
    buttonByTestId(host, 'intentions-refresh').click()
    await flush()

    expect(host.querySelector('[data-testid="intentions-error"]')?.textContent)
      .toContain('安排读取失败，请确认后端可达后重试。')
    expect(host.textContent).not.toContain('买牛奶')
    expect(host.querySelector('[data-testid="intentions-empty"]')).toBeNull()
  })

  it('点刷新会再次请求，请求中按钮禁用并显示「刷新中…」，结果覆盖为最新', async () => {
    const host = mount(IntentionsView)
    await flush()

    const next = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => next.promise)
    const refresh = buttonByTestId(host, 'intentions-refresh')
    refresh.click()
    await flush()

    expect(client.apiRequest).toHaveBeenCalledTimes(2)
    expect(refresh.disabled).toBe(true)
    expect(refresh.textContent?.trim()).toBe('刷新中…')
    // 刷新期间保留上次数据，不闪成骨架
    expect(sectionRows(host, 'today')).toHaveLength(3)

    const updated = overviewPayload()
    updated.sections.today[0].title = '买燕麦奶'
    next.resolve(updated)
    await flush()
    expect(refresh.disabled).toBe(false)
    expect(refresh.textContent?.trim()).toBe('刷新')
    expect(sectionRows(host, 'today')[0]?.textContent).toContain('买燕麦奶')
  })

  it('分区被截断时末尾提示「仅显示最近 N 条」', async () => {
    const payload = overviewPayload()
    payload.limit = 2
    payload.sections.today = payload.sections.today.slice(0, 2)
    payload.totals.today = 9
    payload.truncated.today = true
    client.apiRequest.mockResolvedValue(payload)
    const host = mount(IntentionsView)
    await flush()

    expect(host.querySelector('[data-testid="intentions-truncated-today"]')?.textContent?.trim())
      .toBe('仅显示最近 2 条')
    expect(host.querySelector('[data-testid="intentions-truncated-upcoming"]')).toBeNull()
  })

  it('窗口聚焦与页面回到可见时各刷新一次，页面不可见时不刷新', async () => {
    const host = mount(IntentionsView)
    await flush()
    expect(client.apiRequest).toHaveBeenCalledTimes(1)

    window.dispatchEvent(new Event('focus'))
    await flush()
    expect(client.apiRequest).toHaveBeenCalledTimes(2)

    setVisibility('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    await flush()
    expect(client.apiRequest).toHaveBeenCalledTimes(2)

    setVisibility('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    await flush()
    expect(client.apiRequest).toHaveBeenCalledTimes(3)
    expect(host.querySelector('[data-testid="intentions-error"]')).toBeNull()
  })

  it('请求竞态：先发出的旧响应不覆盖后发出的新响应', async () => {
    const host = mount(IntentionsView)
    await flush()

    const slow = deferred<FixtureOverview>()
    const fast = deferred<FixtureOverview>()
    client.apiRequest
      .mockImplementationOnce(() => slow.promise)
      .mockImplementationOnce(() => fast.promise)

    buttonByTestId(host, 'intentions-refresh').click()
    await flush()
    window.dispatchEvent(new Event('focus'))
    await flush()
    expect(client.apiRequest).toHaveBeenCalledTimes(3)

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
    expect(buttonByTestId(host, 'intentions-refresh').disabled).toBe(false)
  })

  it('卸载后移除焦点/可见监听，迟到的响应与失败不再写状态或报错', async () => {
    const pending = deferred<FixtureOverview>()
    client.apiRequest.mockImplementationOnce(() => pending.promise)
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const addWindow = vi.spyOn(window, 'addEventListener')
    const addDocument = vi.spyOn(document, 'addEventListener')
    const removeWindow = vi.spyOn(window, 'removeEventListener')
    const removeDocument = vi.spyOn(document, 'removeEventListener')
    const host = mount(IntentionsView)
    await flush()

    const focusListener = addWindow.mock.calls.find(([type]) => type === 'focus')?.[1]
    const visibilityListener = addDocument.mock.calls.find(([type]) => type === 'visibilitychange')?.[1]
    expect(typeof focusListener).toBe('function')
    expect(typeof visibilityListener).toBe('function')

    apps.splice(0).forEach((app) => app.unmount())
    // 卸载时用原回调移除两个监听，不会留悬挂监听持续发请求
    expect(removeWindow).toHaveBeenCalledWith('focus', focusListener)
    expect(removeDocument).toHaveBeenCalledWith('visibilitychange', visibilityListener)
    window.dispatchEvent(new Event('focus'))
    document.dispatchEvent(new Event('visibilitychange'))
    await flush()
    expect(client.apiRequest).toHaveBeenCalledTimes(1)

    pending.resolve(overviewPayload())
    await flush()
    expect(errorSpy).not.toHaveBeenCalled()
    expect(host.innerHTML).toBe('')
  })

  it('硬性只读：没有输入框，没有任何写操作按钮，行不可点，只发 GET 请求', async () => {
    const host = mount(IntentionsView)
    await flush()
    buttonByTestId(host, 'intentions-done-toggle').click()
    await flush()

    expect(host.querySelectorAll('input, textarea, select, [contenteditable="true"]')).toHaveLength(0)

    const interactive = [...host.querySelectorAll<HTMLElement>('button, a')]
    expect(interactive.length).toBeGreaterThan(0)
    for (const element of interactive) {
      const label = element.textContent?.trim() ?? ''
      expect(label).toMatch(/^(刷新|刷新中…|重试|重试中…|去对话|已完成（\d+）[▾▸]?)$/)
    }

    const rows = [...host.querySelectorAll<HTMLElement>('[data-testid="intention-row"]')]
    expect(rows.length).toBeGreaterThan(0)
    for (const row of rows) {
      expect(row.tagName).toBe('LI')
      expect(row.getAttribute('role')).toBeNull()
      expect(row.getAttribute('tabindex')).toBeNull()
      expect(row.querySelector('button, a')).toBeNull()
    }

    expect(client.apiRequest.mock.calls.length).toBeGreaterThan(0)
    for (const [method] of client.apiRequest.mock.calls) {
      expect(method).toBe('GET')
    }
  })
})

describe('侧栏「安排」入口', () => {
  it('在「日常」组显示安排入口，当前页为安排时高亮，点击发出 select(intentions)', async () => {
    const selects: string[] = []
    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(AppSidebar, {
      active: 'intentions',
      onSelect: (section: string) => { selects.push(section) },
    })
    app.mount(host)
    apps.push(app)
    await flush()

    const items = [...host.querySelectorAll<HTMLElement>('.nav-item')]
    const intentions = items.find((node) => node.querySelector('.nav-label')?.textContent === '安排')
    expect(intentions).toBeTruthy()
    expect(intentions?.querySelector('.nav-icon')?.textContent).toBe('🗓')
    expect(intentions?.classList.contains('active')).toBe(true)
    expect(intentions?.getAttribute('aria-current')).toBe('page')
    expect(host.textContent).toContain('日常')

    intentions?.click()
    await flush()
    expect(selects).toContain('intentions')
  })
})
