/**
 * 安排变更通知卡片（intention_notice 帧）：
 * 1. 添加安排 → 对话里出现「已添加安排」通知卡片（事项名称、时间尺度、截止/重复），没有按钮；
 * 2. 取消安排 → 「已取消安排」卡片带取消原因；
 * 3. 同一意图同一动作重复到达不重复开卡。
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

describe('安排变更通知卡片', () => {
  it('添加安排：显示「已添加安排」卡片（名称/时间尺度/截止/重复），没有按钮', async () => {
    const host = mount()
    await flush()

    pushNotice({
      action: 'created',
      intentionId: 'int_1',
      title: '定下自己和父母的医保方案',
      horizon: 'month',
      dueAt: '2026-12-28T18:00:00+08:00',
      recur: 'daily',
    })
    await flush()

    const [card] = cards(host)
    expect(card).toBeTruthy()
    expect(card.dataset.noticeAction).toBe('created')
    expect(card.textContent).toContain('已添加安排')
    expect(card.textContent).toContain('本月目标')
    expect(card.textContent).toContain('定下自己和父母的医保方案')
    const meta = card.querySelector('[data-testid="intention-notice-meta"]')?.textContent ?? ''
    expect(meta).toContain('截止 2026-12-28 18:00')
    expect(meta).toContain('重复')
    expect(card.querySelectorAll('button')).toHaveLength(0)
  })

  it('取消安排：显示「已取消安排」卡片与取消原因', async () => {
    const host = mount()
    await flush()

    pushNotice({
      action: 'cancelled',
      intentionId: 'int_2',
      title: '医保方案',
      horizon: 'today',
      reason: '不需要了',
    })
    await flush()

    const [card] = cards(host)
    expect(card).toBeTruthy()
    expect(card.dataset.noticeAction).toBe('cancelled')
    expect(card.textContent).toContain('已取消安排')
    expect(card.textContent).toContain('医保方案')
    expect(card.textContent).toContain('原因：不需要了')
  })

  it('同一意图同一动作重复到达不重复开卡', async () => {
    const host = mount()
    await flush()

    pushNotice({ action: 'created', intentionId: 'int_3', title: '买牛奶' })
    pushNotice({ action: 'created', intentionId: 'int_3', title: '买牛奶' })
    await flush()

    expect(cards(host)).toHaveLength(1)
  })
})
