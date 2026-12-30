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

/** 启动一个带下行连接的 store：mock 连接已 open，返回它的 handlers。 */
async function bootOpen(): Promise<{ store: Store; handlers: StreamHandlers }> {
  const store = await loadStore()
  await store.reloadAll()
  const stream = mocks.streams[mocks.streams.length - 1]
  if (!stream) throw new Error('未建立下行连接')
  return { store, handlers: stream.handlers }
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

describe('安排变更通知卡片（intention_notice 帧）', () => {
  it('添加安排帧：卡片入列表（名称/时间尺度/截止/重复）', async () => {
    const { store, handlers } = await bootOpen()

    handlers.onIntentionNotice?.({
      action: 'created',
      intentionId: 'int_1',
      title: '买牛奶',
      horizon: 'today',
      dueAt: '2026-12-28T18:00:00+08:00',
      recur: 'daily',
    })

    expect(store.chat.intentionNotices).toHaveLength(1)
    expect(store.chat.intentionNotices[0]).toMatchObject({
      action: 'created',
      intentionId: 'int_1',
      title: '买牛奶',
      horizon: 'today',
      dueAt: '2026-12-28T18:00:00+08:00',
      recur: 'daily',
    })
  })

  it('取消安排帧：带取消原因；同一意图同一动作重复到达不重复加卡', async () => {
    const { store, handlers } = await bootOpen()

    const cancelled = {
      action: 'cancelled' as const,
      intentionId: 'int_2',
      title: '医保方案',
      horizon: 'month',
      reason: '不需要了',
    }
    handlers.onIntentionNotice?.(cancelled)
    handlers.onIntentionNotice?.(cancelled)

    expect(store.chat.intentionNotices).toHaveLength(1)
    expect(store.chat.intentionNotices[0]).toMatchObject({
      action: 'cancelled',
      intentionId: 'int_2',
      title: '医保方案',
      horizon: 'month',
      reason: '不需要了',
    })
  })

  it('dismissIntentionNotice 移除卡片', async () => {
    const { store, handlers } = await bootOpen()
    handlers.onIntentionNotice?.({
      action: 'created', intentionId: 'int_3', title: '买牛奶', horizon: 'today',
    })
    const id = store.chat.intentionNotices[0].id

    store.dismissIntentionNotice(id)

    expect(store.chat.intentionNotices).toEqual([])
  })

  it('reloadAll 清空卡片列表', async () => {
    const { store, handlers } = await bootOpen()
    handlers.onIntentionNotice?.({
      action: 'created', intentionId: 'int_4', title: '买牛奶', horizon: 'today',
    })
    expect(store.chat.intentionNotices).toHaveLength(1)

    await store.reloadAll()

    expect(store.chat.intentionNotices).toEqual([])
  })
})
