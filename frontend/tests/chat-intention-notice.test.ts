/**
 * 安排变更通知卡片（时间线条目）：
 * 1. 历史接口返回的卡片条目按时间顺序显示在消息流中（事项名称、时间尺度、
 *    截止/重复或取消原因），没有按钮；
 * 2. 实时通知帧带 eventId/ts 时即时按位置并入，同一事件重复到达/随后历史
 *    同步不重复；
 * 3. 旧服务端通知帧缺 eventId/ts 时只刷新历史，从历史条目补出卡片。
 *
 * 只打桩 WS/语音/路由与 apiRequest；卡片逻辑走真实组件。
 */
import { createApp, h, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  apiRequest: vi.fn(),
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return {
    ...actual,
    apiRequest: mocks.apiRequest,
    currentApiBase: () => 'http://assistant.test/',
  }
})

const routeState = vi.hoisted(() => ({ query: {} as Record<string, string> }))

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

const streamHandlers = vi.hoisted(() => ({
  current: null as Record<string, (...args: unknown[]) => void> | null,
}))

const FakeStreamConnection = vi.hoisted(() => {
  return class {
    constructor(handlers: Record<string, (...args: unknown[]) => void>) {
      streamHandlers.current = handlers
    }
    connect(): void {}
    dispose(): void {}
    sendText(): void {}
  }
})

vi.mock('../src/ws/stream', () => ({
  StreamConnection: FakeStreamConnection,
}))

vi.mock('../src/composables/useVoiceInput', () => ({
  useVoiceInput: () => ({
    state: { value: 'idle' },
    elapsedLabel: { value: '' },
    overlayVisible: { value: false },
    overlayMounted: { value: false },
    overlayFace: { value: null },
    degraded: { value: true },
    inlineError: { value: '' },
    errorKind: { value: 'none' },
    errorText: { value: '' },
    autoStopped: { value: false },
    interrupted: { value: false },
    onMicClick: vi.fn(),
    cancel: vi.fn(),
    dispose: vi.fn(),
  }),
}))

vi.mock('../src/composables/useVoiceSession', () => ({
  useVoiceSession: () => ({
    state: { value: 'idle' },
    start: vi.fn(async () => false),
    stop: vi.fn(async () => {}),
    dispose: vi.fn(),
  }),
}))

vi.mock('../src/composables/useAudioCapture', () => ({
  audioWorkletSupported: () => false,
}))

vi.mock('../src/composables/useImageUpload', () => ({
  IMAGE_ACCEPT: 'image/png',
  useImageUpload: () => ({
    state: { value: 'idle' },
    errorKind: { value: 'none' },
    errorText: { value: '' },
    dispose: vi.fn(),
  }),
}))

import ChatView from '../src/views/ChatView.vue'

const EMPTY_HISTORY = {
  messages: [], has_more: false, next_before: null,
}

const HISTORY_WITH_CARDS = {
  messages: [ // 新 → 旧
    {
      event_id: 'evt_card2', ts: '2026-12-28T10:00:03+08:00', role: 'system', content: '',
      intention_notice: {
        action: 'cancelled', intention_id: 'int_2', title: '医保方案',
        horizon: 'month', reason: '不需要了',
      },
    },
    { event_id: 'evt_a', ts: '2026-12-28T10:00:02+08:00', role: 'assistant', content: '记上了', channel: 'web' },
    {
      event_id: 'evt_card1', ts: '2026-12-28T10:00:01+08:00', role: 'system', content: '',
      intention_notice: {
        action: 'created', intention_id: 'int_1', title: '买牛奶', horizon: 'today',
        due_at: '2026-12-28T18:00:00+08:00', recur: 'daily',
      },
    },
    { event_id: 'evt_u', ts: '2026-12-28T10:00:00+08:00', role: 'user', content: '记一下', channel: 'web' },
    // 缺 intention_notice 的 system 条目：忽略
    { event_id: 'evt_sys', ts: '2026-12-28T10:00:00.500+08:00', role: 'system', content: '' },
  ],
  has_more: false,
  next_before: null,
}

let mounted: ReturnType<typeof createApp> | null = null

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(ChatView)
  mounted.component('router-link', { render() { return h('a') } })
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  await nextTick()
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
  await nextTick()
}

function pushNotice(notice: Record<string, unknown>): void {
  streamHandlers.current?.onIntentionNotice?.({
    action: 'created',
    intentionId: 'int_1',
    title: '买牛奶',
    horizon: 'today',
    ...notice,
  })
}

function cards(host: HTMLElement): HTMLElement[] {
  return [...host.querySelectorAll('[data-testid="intention-notice-card"]')] as HTMLElement[]
}

beforeEach(() => {
  mocks.apiRequest.mockReset()
  routeState.query = {}
  streamHandlers.current = null
  mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
    if (path.startsWith('history?')) return EMPTY_HISTORY
    if (path === 'knowledge/libraries') return { libraries: [] }
    return {}
  })
})

afterEach(() => {
  routeState.query = {}
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('安排变更通知卡片（消息流）', () => {
  it('历史条目按时间顺序显示在消息流中，没有按钮', async () => {
    mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('history?')) return HISTORY_WITH_CARDS
      if (path === 'knowledge/libraries') return { libraries: [] }
      return {}
    })
    const host = mount()
    await flush()

    const rendered = cards(host)
    expect(rendered).toHaveLength(2)
    // 按时间顺序：用户消息 → 已添加安排 → AI 回复 → 已取消安排
    expect(rendered[0].previousElementSibling?.textContent).toContain('记一下')
    expect(rendered[0].nextElementSibling?.textContent).toContain('记上了')
    expect(rendered[1].previousElementSibling?.textContent).toContain('记上了')

    expect(rendered[0].dataset.noticeAction).toBe('created')
    expect(rendered[0].textContent).toContain('已添加安排')
    expect(rendered[0].textContent).toContain('今日')
    expect(rendered[0].textContent).toContain('买牛奶')
    expect(rendered[0].querySelector('[data-testid="intention-notice-meta"]')?.textContent ?? '')
      .toContain('截止 2026-12-28 18:00')
    expect(rendered[0].querySelector('[data-testid="intention-notice-meta"]')?.textContent ?? '')
      .toContain('重复')
    expect(rendered[0].querySelectorAll('button')).toHaveLength(0)

    expect(rendered[1].dataset.noticeAction).toBe('cancelled')
    expect(rendered[1].textContent).toContain('已取消安排')
    expect(rendered[1].textContent).toContain('医保方案')
    expect(rendered[1].textContent).toContain('原因：不需要了')
    expect(rendered[1].querySelectorAll('button')).toHaveLength(0)
  })

  it('实时帧带 eventId/ts：即时按位置并入、重复到达不重复，并触发历史刷新', async () => {
    const host = mount()
    await flush()
    const historyCallsBefore = mocks.apiRequest.mock.calls
      .filter(([, path]) => typeof path === 'string' && path.startsWith('history?')).length

    const notice = {
      action: 'cancelled',
      intentionId: 'int_2',
      title: '医保方案',
      horizon: 'month',
      reason: '不需要了',
      eventId: 'evt_card2',
      ts: '2026-12-28T10:04:00+08:00',
    }
    pushNotice(notice)
    pushNotice(notice) // 重复到达（随后历史同步也是同一 event_id）
    await flush()

    const rendered = cards(host)
    expect(rendered).toHaveLength(1)
    expect(rendered[0].dataset.noticeAction).toBe('cancelled')
    expect(rendered[0].textContent).toContain('原因：不需要了')
    const historyCallsAfter = mocks.apiRequest.mock.calls
      .filter(([, path]) => typeof path === 'string' && path.startsWith('history?')).length
    expect(historyCallsAfter).toBeGreaterThan(historyCallsBefore)
  })

  it('旧服务端帧缺 eventId/ts：只刷新历史，从历史条目补出卡片且不重复', async () => {
    mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('history?')) return EMPTY_HISTORY
      if (path === 'knowledge/libraries') return { libraries: [] }
      return {}
    })
    const host = mount()
    await flush()

    mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('history?')) return HISTORY_WITH_CARDS
      if (path === 'knowledge/libraries') return { libraries: [] }
      return {}
    })
    pushNotice({
      action: 'cancelled', intentionId: 'int_2', title: '医保方案',
      horizon: 'month', reason: '不需要了',
    })
    await flush()

    const rendered = cards(host)
    expect(rendered).toHaveLength(2)
    expect(rendered[1].dataset.noticeAction).toBe('cancelled')
    expect(rendered[1].textContent).toContain('原因：不需要了')
  })
})
