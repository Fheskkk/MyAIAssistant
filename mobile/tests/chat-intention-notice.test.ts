import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { StreamHandlers, StreamStatus } from '../src/ws/stream'

interface FakeStream {
  handlers: StreamHandlers
  status: StreamStatus
  connect(): void
  dispose(): void
}

const mocks = vi.hoisted(() => ({
  postInteractiveAction: vi.fn(),
  getGlobalHistory: vi.fn(),
  getHistoryRaw: vi.fn(),
  settings: {
    serverBase: 'http://127.0.0.1:8800',
    apiToken: 'token',
  },
  updateSettings: vi.fn(),
  streams: [] as FakeStream[],
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return {
    ...actual,
    postInteractiveAction: mocks.postInteractiveAction,
    getGlobalHistory: mocks.getGlobalHistory,
    getHistoryRaw: mocks.getHistoryRaw,
    wsUrlFor: (base: string) => `${base.replace(/^http/, 'ws')}/stream`,
  }
})

vi.mock('../src/stores/settings', () => ({
  settings: mocks.settings,
  updateSettings: mocks.updateSettings,
}))

vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: vi.fn(async () => ({ value: null })),
    set: vi.fn(async () => undefined),
  },
}))

vi.mock('../src/stores/brand', () => ({
  loadBrand: vi.fn(),
}))

vi.mock('../src/ws/stream', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/ws/stream')>()
  return {
    ...actual,
    StreamConnection: class implements FakeStream {
      status: StreamStatus = 'closed'

      constructor(public url: string, public handlers: StreamHandlers) {
        mocks.streams.push(this)
      }

      connect(): void {
        this.status = 'open'
        this.handlers.onStatus?.('open')
      }

      dispose(): void {
        this.status = 'closed'
        this.handlers.onStatus?.('closed')
      }
    },
  }
})

async function loadStore() {
  return import('../src/stores/chat')
}

type Store = Awaited<ReturnType<typeof loadStore>>

async function flush(): Promise<void> {
  for (let i = 0; i < 6; i += 1) await Promise.resolve()
}

/** 启动一个带下行连接的 store：mock 连接已 open，返回它的 handlers。 */
async function bootOpen(): Promise<{ store: Store; handlers: StreamHandlers }> {
  const store = await loadStore()
  await store.reloadAll()
  await flush()
  const stream = mocks.streams[mocks.streams.length - 1]
  if (!stream) throw new Error('未建立下行连接')
  return { store, handlers: stream.handlers }
}

function cardWire(overrides: Record<string, unknown> = {}) {
  return {
    event_id: 'evt_card',
    ts: '2026-12-28T10:00:05+08:00',
    role: 'system',
    content: '',
    intention_notice: {
      action: 'created',
      intention_id: 'int_1',
      title: '买牛奶',
      horizon: 'today',
      due_at: '2026-12-28T18:00:00+08:00',
      recur: 'daily',
    },
    ...overrides,
  }
}

beforeEach(() => {
  vi.resetModules()
  vi.clearAllMocks()
  mocks.postInteractiveAction.mockReset()
  mocks.getGlobalHistory.mockReset()
  mocks.getHistoryRaw.mockReset()
  vi.useFakeTimers()
  mocks.streams.length = 0
  Object.assign(mocks.settings, {
    serverBase: 'http://127.0.0.1:8800',
    apiToken: 'token',
  })
  mocks.getHistoryRaw.mockResolvedValue([])
  mocks.getGlobalHistory.mockResolvedValue({
    messages: [],
    has_more: false,
    next_before: null,
  })
})

afterEach(() => {
  vi.useRealTimers()
})

describe('安排变更通知卡片（进入消息流）', () => {
  it('历史条目按时间顺序并入消息流（刷新/重开仍在），旧客户端式的 system 条目被忽略', async () => {
    const page = {
      messages: [ // 新 → 旧
        { event_id: 'evt_a', ts: '2026-12-28T10:00:10+08:00', role: 'assistant', content: '记上了' },
        cardWire(),
        { event_id: 'evt_unknown_sys', ts: '2026-12-28T10:00:04+08:00', role: 'system', content: '' },
        { event_id: 'evt_u', ts: '2026-12-28T10:00:00+08:00', role: 'user', content: '记一下买牛奶' },
      ],
      has_more: false,
      next_before: null,
    }
    mocks.getGlobalHistory.mockResolvedValue(page)
    mocks.getHistoryRaw.mockResolvedValue(page)

    const { store } = await bootOpen()

    expect(store.chat.timeline.map((m) => m.eventId)).toEqual([
      'evt_u', 'evt_card', 'evt_a',
    ])
    const entries = store.transcript.value
    expect(entries.map((e) => e.key)).toEqual([
      'evt:evt_u', 'evt:evt_card', 'evt:evt_a',
    ])
    const card = entries[1]
    expect(card.role).toBe('system')
    expect(card.content).toBe('')
    expect(card.intentionNotice).toEqual({
      action: 'created',
      intentionId: 'int_1',
      title: '买牛奶',
      horizon: 'today',
      dueAt: '2026-12-28T18:00:00+08:00',
      recur: 'daily',
    })
  })

  it('实时帧带 eventId/ts：按时间位置即时并入时间线，重复到达不重复，并触发刷新', async () => {
    const page = {
      messages: [ // 新 → 旧：用户提问与 AI 回复各一条
        { event_id: 'evt_a', ts: '2026-12-28T10:00:10+08:00', role: 'assistant', content: '记上了' },
        { event_id: 'evt_u', ts: '2026-12-28T10:00:00+08:00', role: 'user', content: '记一下买牛奶' },
      ],
      has_more: false,
      next_before: null,
    }
    mocks.getGlobalHistory.mockResolvedValue(page)
    mocks.getHistoryRaw.mockResolvedValue(page)
    const { store, handlers } = await bootOpen()
    const historyCalls = mocks.getGlobalHistory.mock.calls.length
    const snapshotCalls = mocks.getHistoryRaw.mock.calls.length

    const notice = {
      action: 'created' as const,
      intentionId: 'int_1',
      title: '买牛奶',
      horizon: 'today',
      dueAt: '2026-12-28T18:00:00+08:00',
      eventId: 'evt_card',
      ts: '2026-12-28T10:00:05+08:00',
    }
    handlers.onIntentionNotice?.(notice)
    handlers.onIntentionNotice?.(notice) // 重复到达（或随后历史条目）按 eventId 去重
    await flush()

    expect(store.chat.timeline.map((m) => m.eventId)).toEqual([
      'evt_u', 'evt_card', 'evt_a',
    ])
    const card = store.transcript.value.find((e) => e.key === 'evt:evt_card')
    expect(card?.intentionNotice).toMatchObject({
      action: 'created', intentionId: 'int_1', title: '买牛奶', horizon: 'today',
    })
    expect(mocks.getGlobalHistory.mock.calls.length).toBeGreaterThan(historyCalls)
    expect(mocks.getHistoryRaw.mock.calls.length).toBeGreaterThan(snapshotCalls)
  })

  it('旧服务端通知帧缺 eventId/ts：不本地造卡，只触发刷新（不报错）', async () => {
    const { store, handlers } = await bootOpen()
    const historyCalls = mocks.getGlobalHistory.mock.calls.length

    handlers.onIntentionNotice?.({
      action: 'cancelled', intentionId: 'int_2', title: '医保方案',
      horizon: 'month', reason: '不需要了',
    })
    await flush()

    expect(store.chat.timeline).toEqual([])
    expect(mocks.getGlobalHistory.mock.calls.length).toBeGreaterThan(historyCalls)
  })

  it('取消卡片带取消原因与回溯出的时间尺度', async () => {
    const page = {
      messages: [cardWire({
        event_id: 'evt_cancel',
        intention_notice: {
          action: 'cancelled', intention_id: 'int_2', title: '医保方案',
          horizon: 'month', reason: '不需要了',
        },
      })],
      has_more: false,
      next_before: null,
    }
    mocks.getGlobalHistory.mockResolvedValue(page)
    mocks.getHistoryRaw.mockResolvedValue(page)

    const { store } = await bootOpen()

    const entry = store.transcript.value[0]
    expect(entry.intentionNotice).toMatchObject({
      action: 'cancelled', intentionId: 'int_2', title: '医保方案',
      horizon: 'month', reason: '不需要了',
    })
  })
})
