import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/client'
import type { AppSettings } from '../src/stores/settings'
import type { OutboxEntry } from '../src/core/outbox'
import type { StreamHandlers, StreamStatus } from '../src/ws/stream'

interface FakeStream {
  url: string
  handlers: StreamHandlers
  status: StreamStatus
  disposed: boolean
  connect(): void
  dispose(): void
  emitStatus(status: StreamStatus): void
}

const mocks = vi.hoisted(() => ({
  getGlobalHistory: vi.fn(),
  getHistoryRaw: vi.fn(),
  postChat: vi.fn(),
  stopChat: vi.fn(),
  settings: {
    serverBase: 'http://127.0.0.1:8800',
    apiToken: 'token',
  },
  updateSettings: vi.fn(),
  streams: [] as FakeStream[],
  preferences: new Map<string, string>(),
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return {
    ...actual,
    getGlobalHistory: mocks.getGlobalHistory,
    getHistoryRaw: mocks.getHistoryRaw,
    postChat: mocks.postChat,
    stopChat: mocks.stopChat,
    wsUrlFor: (base: string) => `${base.replace(/^http/, 'ws')}/stream`,
  }
})

vi.mock('../src/stores/settings', () => ({
  settings: mocks.settings,
  updateSettings: mocks.updateSettings,
}))

vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: vi.fn(async ({ key }: { key: string }) => ({ value: mocks.preferences.get(key) ?? null })),
    set: vi.fn(async ({ key, value }: { key: string; value: string }) => {
      mocks.preferences.set(key, value)
    }),
  },
}))

vi.mock('../src/stores/brand', () => ({
  loadBrand: vi.fn(),
}))

vi.mock('../src/ws/stream', () => ({
  StreamConnection: class implements FakeStream {
    status: StreamStatus = 'closed'
    disposed = false

    constructor(
      public url: string,
      public handlers: StreamHandlers,
    ) {
      mocks.streams.push(this)
    }

    connect(): void {
      this.emitStatus('connecting')
    }

    dispose(): void {
      this.disposed = true
      this.emitStatus('closed')
    }

    emitStatus(status: StreamStatus): void {
      this.status = status
      this.handlers.onStatus?.(status)
    }
  },
}))

function pendingEntry(clientMessageId = 'cmid-1'): OutboxEntry {
  return {
    clientMessageId,
    text: '你好',
    createdAt: '2026-12-04T09:00:00',
    attempts: 0,
    state: 'pending',
  }
}

async function loadStore() {
  return import('../src/stores/chat')
}

type Store = Awaited<ReturnType<typeof loadStore>>

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((res) => {
    resolve = res
  })
  return { promise, resolve }
}

const USER_MSG = {
  event_id: 'evt-user-1',
  ts: '2026-12-04T09:00:01Z',
  role: 'user',
  content: '你好',
  client_message_id: 'cmid-1',
}

function nowIso(): string {
  return new Date(Date.now()).toISOString()
}

/** 服务端落账的未完成回复；ts 默认取当前假时钟，晚于本轮开始。 */
function persistedIncomplete(content: string, ts: string = nowIso()) {
  return { event_id: 'evt-assistant-1', ts, role: 'assistant', content, incomplete: true }
}

/** 发出一条消息并让草稿流出 text。先让发送自带的 +250ms 刷新跑完，
 *  这样之后观察到的快照请求才是收尾（停止）自己发起的那一个。 */
async function startTurn(text: string): Promise<Store> {
  const store = await loadStore()
  await store.reloadAll()
  store.chat.outbox = [pendingEntry()]
  await store.flushOutbox()
  mocks.streams[0].handlers.onDelta?.(text)
  await vi.advanceTimersByTimeAsync(1000)
  return store
}

function assistantBubbles(store: Store) {
  return store.transcript.value.filter((entry) => entry.role === 'assistant')
}

/** 最小的 WebSocket 替身：真实的 StreamConnection 只用到 addEventListener / readyState / binaryType。 */
class WireSocket {
  readyState = 0
  binaryType = ''
  private listeners = new Map<string, Array<(event: unknown) => void>>()

  addEventListener(type: string, listener: (event: unknown) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener])
  }

  emit(type: string, event: unknown = {}): void {
    for (const listener of this.listeners.get(type) ?? []) listener(event)
  }

  close(): void {}
}

/** 用真实的 StreamConnection（含帧解析与分发）把服务端下行的原始 JSON 文本帧，
 *  投递给聊天 store 登记的回调；返回逐帧发送函数。store 自己持有的下行连接是上面
 *  mock 出来的替身，这里借它的回调对接，让帧文本走完真实的解析路径。 */
async function openRealDownlink(handlers: StreamHandlers) {
  const { StreamConnection } = await vi.importActual<typeof import('../src/ws/stream')>('../src/ws/stream')
  const socket = new WireSocket()
  const downlink = new StreamConnection('ws://127.0.0.1:8800/stream', handlers, {
    wsFactory: () => socket as unknown as WebSocket,
  })
  downlink.connect()
  socket.readyState = 1
  socket.emit('open')
  return (frame: Record<string, unknown>) => socket.emit('message', { data: JSON.stringify(frame) })
}

beforeEach(() => {
  vi.resetModules()
  vi.clearAllMocks()
  // 清掉上一条用例遗留的 mockImplementationOnce 队列（失败的用例不会消费完它），
  // 否则它会漏进下一条用例，表现成无关的超时
  for (const fn of [mocks.getGlobalHistory, mocks.getHistoryRaw, mocks.postChat, mocks.stopChat]) {
    fn.mockReset()
  }
  vi.useFakeTimers()
  mocks.streams.length = 0
  mocks.preferences.clear()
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
  mocks.postChat.mockResolvedValue({ status: 'accepted', turn_ref: 'turn-1' })
  mocks.stopChat.mockResolvedValue({ status: 'accepted' })
})

afterEach(() => {
  vi.useRealTimers()
})

describe('移动端对话状态机', () => {
  it('响应丢失后先在全局历史中对账，已落账则不重复 POST', async () => {
    const { chat, flushOutbox } = await loadStore()
    chat.outbox = [pendingEntry()]
    mocks.postChat.mockRejectedValueOnce(new ApiError('network', 0, '响应丢失'))

    await flushOutbox()

    expect(chat.outbox[0]).toMatchObject({ state: 'pending', attempts: 1 })
    mocks.getHistoryRaw.mockResolvedValueOnce([
      {
        event_id: 'evt-user-1',
        ts: '2026-12-04T09:00:01Z',
        role: 'user',
        content: '你好',
        client_message_id: 'cmid-1',
      },
    ])
    await vi.advanceTimersByTimeAsync(2000)

    expect(mocks.getHistoryRaw).toHaveBeenCalledWith()
    expect(mocks.postChat).toHaveBeenCalledTimes(1)
    expect(chat.outbox).toEqual([])
  })

  it('对账失败仍用原幂等键重发，由服务端去重兜底', async () => {
    const { chat, flushOutbox } = await loadStore()
    chat.outbox = [pendingEntry()]
    mocks.postChat.mockRejectedValueOnce(new ApiError('network', 0, '响应丢失'))

    await flushOutbox()
    mocks.getHistoryRaw.mockRejectedValueOnce(new ApiError('network', 0, '对账失败'))
    await vi.advanceTimersByTimeAsync(2000)

    expect(mocks.postChat).toHaveBeenCalledTimes(2)
    expect(mocks.postChat.mock.calls[0][0]).toEqual(mocks.postChat.mock.calls[1][0])
    expect(mocks.postChat.mock.calls[1][0].client_message_id).toBe('cmid-1')
    expect(chat.outbox[0]).toMatchObject({ state: 'sent', attempts: 1 })
  })

  it('启动即加载全局时间线（旧→新）并连接唯一 /stream 下行（不依赖本地会话身份）', async () => {
    mocks.getGlobalHistory.mockResolvedValueOnce({
      messages: [
        {
          event_id: 'evt-2',
          ts: '2026-12-04T09:00:02Z',
          role: 'assistant',
          content: '较新回答',
        },
        {
          event_id: 'evt-1',
          ts: '2026-12-04T09:00:01Z',
          role: 'user',
          content: '较早提问',
        },
      ],
      has_more: true,
      next_before: 'cursor-1',
    })
    const { chat, reloadAll, transcript } = await loadStore()

    await reloadAll()

    expect(mocks.getGlobalHistory).toHaveBeenCalledWith(50)
    expect(chat.timelineCursor).toBe('cursor-1')
    expect(chat.timeline.map((message) => message.eventId)).toEqual(['evt-1', 'evt-2'])
    expect(transcript.value.map((entry) => entry.content)).toEqual(['较早提问', '较新回答'])
    expect(chat.timelineHasMore).toBe(true)
    expect(mocks.streams).toHaveLength(1)
    expect(mocks.streams[0].url).toBe('ws://127.0.0.1:8800/stream')
  })

  it('上滑加载更早消息时保留已有时间线并按游标翻页', async () => {
    mocks.getGlobalHistory.mockResolvedValueOnce({
      messages: [
        {
          event_id: 'evt-2',
          ts: '2026-12-04T09:00:02Z',
          role: 'assistant',
          content: '较新回答',
        },
      ],
      has_more: true,
      next_before: 'cursor-1',
    })
    const { chat, reloadAll, loadOlderTimeline } = await loadStore()
    await reloadAll()

    mocks.getGlobalHistory.mockResolvedValueOnce({
      messages: [
        {
          event_id: 'evt-1',
          ts: '2026-12-04T09:00:01Z',
          role: 'user',
          content: '较早提问',
        },
      ],
      has_more: false,
      next_before: null,
    })

    const added = await loadOlderTimeline()

    expect(added).toBe(true)
    // 只用 next_before 不透明游标翻页（无旧游标回落）
    expect(mocks.getGlobalHistory).toHaveBeenLastCalledWith(50, 'cursor-1')
    expect(chat.timeline.map((message) => message.eventId)).toEqual(['evt-1', 'evt-2'])
    expect(chat.timelineHasMore).toBe(false)
  })

  it('done 丢失后，出现本轮之后的 assistant 快照即复位运行态并清理草稿', async () => {
    const { chat, flushOutbox, reloadAll, refreshHistory } = await loadStore()
    await reloadAll()
    chat.outbox = [pendingEntry()]
    await flushOutbox()
    expect(chat.running).toBe(true)

    mocks.streams[0].handlers.onDelta?.('尚未收尾的草稿')
    expect(chat.streamingText).toBe('尚未收尾的草稿')
    mocks.getHistoryRaw.mockResolvedValueOnce([
      {
        event_id: 'evt-user-1',
        ts: '2026-12-04T09:00:01Z',
        role: 'user',
        content: '你好',
        client_message_id: 'cmid-1',
      },
      {
        event_id: 'evt-assistant-1',
        ts: new Date(Date.now() + 1000).toISOString(),
        role: 'assistant',
        content: '权威完整回答',
      },
    ])
    await refreshHistory()

    expect(chat.running).toBe(false)
    expect(chat.streaming).toBe(false)
    expect(chat.streamingText).toBe('')
    expect(chat.outbox).toEqual([])
    expect(chat.serverMessages.at(-1)?.content).toBe('权威完整回答')
  })

  it('停止且已有文字：草稿留到快照换成未完成的权威消息（一个气泡、带标记）', async () => {
    const { chat, transcript } = await startTurn('已经展示的半句')

    mocks.getHistoryRaw.mockResolvedValue([USER_MSG, persistedIncomplete('已经展示的半句')])
    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })

    // 停止瞬间：文字留着，标未完成，运行态已收口，没有打字光标
    expect(chat.running).toBe(false)
    expect(chat.streamingText).toBe('已经展示的半句')
    expect(chat.pendingIncomplete).toBe(true)
    expect(transcript.value.at(-1)).toMatchObject({
      content: '已经展示的半句',
      incomplete: true,
      streaming: false,
    })

    // 停止自己发起的刷新把草稿换成落账消息
    await vi.advanceTimersByTimeAsync(300)

    expect(chat.streamingText).toBe('')
    expect(chat.pendingIncomplete).toBe(false)
    expect(transcript.value).toHaveLength(2)
    expect(transcript.value.at(-1)).toMatchObject({ content: '已经展示的半句', incomplete: true })
  })

  it('停止但只输出了空白字符：同样立即清空，不标未完成', async () => {
    const { chat, transcript } = await startTurn('  \n ')

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })

    expect(chat.streamingText).toBe('')
    expect(chat.pendingIncomplete).toBe(false)
    expect(chat.running).toBe(false)
    expect(transcript.value.filter((entry) => entry.role === 'assistant')).toEqual([])
  })

  it('未完成草稿待确认期间切换服务器（reloadAll）：草稿不泄漏到新连接', async () => {
    const { chat, reloadAll } = await startTurn('旧服务器的未完成草稿')

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    expect(chat.pendingIncomplete).toBe(true)

    mocks.settings.serverBase = 'http://other.test:8800'
    await reloadAll()

    expect(chat.pendingIncomplete).toBe(false)
    expect(chat.streamingText).toBe('')
    expect(chat.timeline).toEqual([])
    expect(mocks.streams).toHaveLength(2)
    expect(mocks.streams[1].url).toBe('ws://other.test:8800/stream')
  })

  it('通话与主时间线共用 /stream 下行（无会话参数）；刷新通话落账面走全局历史', async () => {
    const store = await loadStore()
    await store.reloadAll()
    expect(mocks.streams).toHaveLength(1)
    expect(mocks.streams[0].url).toBe('ws://127.0.0.1:8800/stream')

    mocks.getHistoryRaw.mockClear()
    mocks.getGlobalHistory.mockClear()
    store.refreshVoiceCallConversation()
    await vi.advanceTimersByTimeAsync(100)
    expect(mocks.getHistoryRaw).toHaveBeenCalledWith()
    expect(mocks.getGlobalHistory).toHaveBeenCalledWith(50)
  })

  it('真实下行帧：chunk 帧让回复文字逐段变长，收尾帧之后由落账的回复换掉草稿', async () => {
    const store = await loadStore()
    await store.reloadAll()
    store.chat.outbox = [pendingEntry()]
    await store.flushOutbox()
    const send = await openRealDownlink(mocks.streams[0].handlers)

    send({ type: 'chunk', session_id: 's1', delta: '你' })
    send({ type: 'chunk', session_id: 's1', delta: '好呀' })

    expect(store.chat.streaming).toBe(true)
    expect(store.chat.streamingText).toBe('你好呀')
    expect(store.transcript.value.at(-1)).toMatchObject({ role: 'assistant', content: '你好呀', streaming: true })

    mocks.getHistoryRaw.mockResolvedValue([
      USER_MSG,
      { event_id: 'evt-assistant-1', ts: nowIso(), role: 'assistant', content: '你好呀' },
    ])
    send({ type: 'run_state', session_id: 's1', turn_ref: 'turn-1', state: 'completed' })
    send({ type: 'done' })
    await vi.advanceTimersByTimeAsync(300)

    expect(store.chat.streaming).toBe(false)
    expect(store.chat.running).toBe(false)
    expect(store.chat.streamingText).toBe('')
    expect(assistantBubbles(store)).toEqual([
      expect.objectContaining({ key: 'evt:evt-assistant-1', content: '你好呀' }),
    ])
  })
})

describe('移动端对话状态机：被停止/中断的未完成草稿如何收口', () => {
  it.each(['cancelled', 'failed'] as const)(
    '真实帧序 run_state(%s) 先、done 后，快照及时返回：只剩一个带标记的气泡，之后稳定',
    async (state) => {
      const store = await startTurn('半句')
      const handlers = mocks.streams[0].handlers
      mocks.getHistoryRaw.mockResolvedValue([USER_MSG, persistedIncomplete('半句')])

      handlers.onRunState?.({ turnRef: 'turn-1', state })
      handlers.onDone?.()
      await vi.advanceTimersByTimeAsync(300)

      expect(store.chat.streamingText).toBe('')
      expect(store.chat.pendingIncomplete).toBe(false)
      expect(store.chat.running).toBe(false)
      expect(assistantBubbles(store)).toHaveLength(1)
      expect(assistantBubbles(store)[0]).toMatchObject({ content: '半句', incomplete: true })

      await vi.advanceTimersByTimeAsync(10_000)
      expect(assistantBubbles(store)).toHaveLength(1)
      expect(store.chat.pendingIncomplete).toBe(false)
    },
  )

  it.each(['cancelled', 'failed'] as const)(
    '真实帧序 run_state(%s) 先、done 后，快照慢于 4 秒：草稿一直留到快照到达，收口后不留待确认标记',
    async (state) => {
      const store = await startTurn('半句')
      const handlers = mocks.streams[0].handlers
      const slow = deferred<unknown[]>()
      mocks.getHistoryRaw.mockImplementation(() => slow.promise)
      const stopTs = nowIso()

      handlers.onRunState?.({ turnRef: 'turn-1', state })
      handlers.onDone?.()
      await vi.advanceTimersByTimeAsync(6000)

      // done 带来的 4 秒兜底不得清掉待确认的草稿：快照还没回来，文字必须留着
      expect(store.chat.streamingText).toBe('半句')
      expect(store.chat.pendingIncomplete).toBe(true)
      expect(assistantBubbles(store)).toHaveLength(1)
      expect(assistantBubbles(store)[0]).toMatchObject({ content: '半句', incomplete: true })

      slow.resolve([USER_MSG, persistedIncomplete('半句', stopTs)])
      await vi.advanceTimersByTimeAsync(0)

      expect(store.chat.streamingText).toBe('')
      expect(store.chat.pendingIncomplete).toBe(false)
      expect(assistantBubbles(store)).toHaveLength(1)
      expect(assistantBubbles(store)[0]).toMatchObject({ content: '半句', incomplete: true })
    },
  )

  it('done 先于 run_state(cancelled) 到达：成功收尾的兜底计时被取消，草稿同样留到快照收口', async () => {
    const store = await startTurn('半句')
    const handlers = mocks.streams[0].handlers
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {}))

    handlers.onDone?.()
    handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(6000)

    expect(store.chat.streamingText).toBe('半句')
    expect(store.chat.pendingIncomplete).toBe(true)
  })

  it('停止时 WS 正断着、一个收尾帧也没收到：重连后的快照把草稿换成落账的未完成消息', async () => {
    const store = await startTurn('半句')
    mocks.streams[0].emitStatus('reconnecting')
    mocks.getHistoryRaw.mockResolvedValue([USER_MSG, persistedIncomplete('半句')])

    mocks.streams[0].emitStatus('open')
    await vi.advanceTimersByTimeAsync(10)

    expect(store.chat.running).toBe(false)
    expect(store.chat.streamingText).toBe('')
    expect(assistantBubbles(store)).toHaveLength(1)
    expect(assistantBubbles(store)[0]).toMatchObject({ content: '半句', incomplete: true })
  })

  it('停止前发出、停止后才返回的旧快照证明不了“没有回复”：草稿保留，并补发一次新快照', async () => {
    const store = await startTurn('半句')
    const stale = deferred<unknown[]>()
    const fresh = deferred<unknown[]>()
    mocks.getHistoryRaw.mockClear()
    mocks.getHistoryRaw
      .mockImplementationOnce(() => stale.promise)
      .mockImplementationOnce(() => fresh.promise)
    const inflight = store.refreshHistory() // 停止之前发出的请求

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300) // 停止自己的刷新并入这个在途请求，不另发
    expect(mocks.getHistoryRaw).toHaveBeenCalledTimes(1)

    stale.resolve([USER_MSG]) // 服务端在落账之前就答了：没有回复，但这不能说明本轮没有落账
    await inflight

    expect(store.chat.streamingText).toBe('半句')
    expect(store.chat.pendingIncomplete).toBe(true)
    expect(mocks.getHistoryRaw).toHaveBeenCalledTimes(2) // 旧答案到达后补发了一次新请求

    fresh.resolve([USER_MSG, persistedIncomplete('半句')])
    await vi.advanceTimersByTimeAsync(0)

    expect(store.chat.streamingText).toBe('')
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(assistantBubbles(store)).toHaveLength(1)
    expect(assistantBubbles(store)[0]).toMatchObject({ content: '半句', incomplete: true })
  })

  it('收口刷新失败：按退避重试，次数有上限；到上限后草稿仍在，之后任一次成功的刷新照常收口', async () => {
    const store = await startTurn('半句')
    const attemptTimes: number[] = []
    mocks.getHistoryRaw.mockImplementation(async () => {
      attemptTimes.push(Date.now())
      throw new ApiError('network', 0, '断网')
    })

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(10 * 60_000)

    // 停止自己的刷新失败后又重试了几次，间隔逐次拉长，总次数有上限
    expect(attemptTimes.length).toBeGreaterThanOrEqual(3)
    expect(attemptTimes.length).toBeLessThanOrEqual(8)
    const gaps = attemptTimes.slice(1).map((time, index) => time - attemptTimes[index])
    gaps.slice(1).forEach((gap, index) => expect(gap).toBeGreaterThan(gaps[index]))

    // 上限之后不再自己请求；草稿留着，等回前台/重连/下一次发送
    const total = attemptTimes.length
    await vi.advanceTimersByTimeAsync(10 * 60_000)
    expect(attemptTimes.length).toBe(total)
    expect(store.chat.streamingText).toBe('半句')
    expect(store.chat.pendingIncomplete).toBe(true)

    mocks.getHistoryRaw.mockResolvedValue([USER_MSG, persistedIncomplete('半句')])
    await store.refreshHistory()
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(assistantBubbles(store)).toHaveLength(1)
  })

  it('收口刷新失败一次后重试成功：草稿换成落账消息，之后不再请求', async () => {
    const store = await startTurn('半句')
    mocks.getHistoryRaw.mockRejectedValueOnce(new ApiError('network', 0, '断网'))
    mocks.getHistoryRaw.mockResolvedValue([USER_MSG, persistedIncomplete('半句')])

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300)
    expect(store.chat.pendingIncomplete).toBe(true) // 第一次失败，仍在等

    await vi.advanceTimersByTimeAsync(10_000)
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(assistantBubbles(store)).toHaveLength(1)
    expect(assistantBubbles(store)[0]).toMatchObject({ content: '半句', incomplete: true })

    const calls = mocks.getHistoryRaw.mock.calls.length
    await vi.advanceTimersByTimeAsync(5 * 60_000)
    expect(mocks.getHistoryRaw.mock.calls.length).toBe(calls)
  })

  it('待确认期间用户又发了一条：旧草稿让位，新回复不并入旧文字，也不被迟到的旧快照清掉', async () => {
    const store = await startTurn('旧草稿')
    const handlers = mocks.streams[0].handlers
    const stopTs = nowIso()
    const slow = deferred<unknown[]>()
    mocks.getHistoryRaw.mockImplementation(() => slow.promise) // 旧草稿的收口刷新一直没回来
    handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    handlers.onDone?.()
    await vi.advanceTimersByTimeAsync(300)
    expect(store.chat.pendingIncomplete).toBe(true)

    // 第二条被服务端接受：新一轮开始，旧草稿让位（落账的旧残篇随刷新到达）
    mocks.postChat.mockResolvedValue({ session_id: 's1', status: 'accepted', turn_ref: 'turn-2' })
    store.chat.outbox = [pendingEntry('cmid-2')]
    await store.flushOutbox()
    expect(store.chat.running).toBe(true)
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(store.chat.streamingText).toBe('')

    handlers.onDelta?.('新回答')
    expect(store.chat.streamingText).toBe('新回答')
    expect(store.transcript.value.at(-1)).toMatchObject({ content: '新回答', streaming: true })
    expect(store.transcript.value.at(-1)?.incomplete).toBeUndefined()

    // 旧快照现在才回来（旧残篇 + 新用户消息，没有新回复）：不得复位这一轮，也不得清掉实时草稿
    slow.resolve([
      USER_MSG,
      persistedIncomplete('旧草稿', stopTs),
      { ...USER_MSG, event_id: 'evt-user-2', ts: nowIso(), client_message_id: 'cmid-2' },
    ])
    await vi.advanceTimersByTimeAsync(300)

    expect(store.chat.running).toBe(true)
    expect(store.chat.streamingText).toBe('新回答')
    expect(store.transcript.value.filter((entry) => entry.incomplete)).toHaveLength(1)
    expect(store.transcript.value.at(-1)).toMatchObject({ content: '新回答', streaming: true })
  })

  it('待确认期间他端开了新一轮（首个 delta）：旧草稿让位，新文字不并入旧文字', async () => {
    const store = await startTurn('旧草稿')
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {}))
    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300)
    expect(store.chat.pendingIncomplete).toBe(true)

    mocks.streams[0].handlers.onDelta?.('他端的新回答')

    expect(store.chat.streamingText).toBe('他端的新回答')
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(store.transcript.value.at(-1)).toMatchObject({ content: '他端的新回答', streaming: true })
    expect(store.transcript.value.at(-1)?.incomplete).toBeUndefined()
  })

  it('待确认期间离线发送：发送没成功就不算新一轮，旧草稿保留且排在待发气泡之前', async () => {
    const store = await startTurn('旧草稿')
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {}))
    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300)

    mocks.postChat.mockRejectedValue(new ApiError('network', 0, '离线'))
    await store.sendMessage('离线时的新问题')
    await vi.advanceTimersByTimeAsync(0)

    expect(store.chat.pendingIncomplete).toBe(true)
    expect(store.chat.streamingText).toBe('旧草稿')
    const draftIndex = store.transcript.value.findIndex((entry) => entry.key === 'stream')
    const pendingIndex = store.transcript.value.findIndex((entry) => entry.outboxState === 'pending')
    expect(draftIndex).toBeGreaterThanOrEqual(0)
    expect(draftIndex).toBeLessThan(pendingIndex)
  })

  it('成功收尾后全局时间线先到：草稿同样就地收口，不出现双气泡', async () => {
    const store = await startTurn('完整回答')
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {}))
    mocks.getGlobalHistory.mockResolvedValue({
      messages: [{ event_id: 'evt-assistant-1', ts: nowIso(), role: 'assistant', content: '完整回答' }, USER_MSG],
      has_more: false,
    })

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'completed' })
    mocks.streams[0].handlers.onDone?.()
    await vi.advanceTimersByTimeAsync(300)

    expect(assistantBubbles(store)).toHaveLength(1)
    expect(store.chat.streamingText).toBe('')
  })

  it('成功收尾（completed → done）：第一份确认快照就换掉草稿，不等 4 秒兜底，气泡只有一个', async () => {
    const store = await startTurn('完整回答')
    mocks.getHistoryRaw.mockResolvedValue([
      USER_MSG,
      { event_id: 'evt-assistant-1', ts: nowIso(), role: 'assistant', content: '完整回答' },
    ])

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'completed' })
    mocks.streams[0].handlers.onDone?.()
    await vi.advanceTimersByTimeAsync(300)

    expect(store.chat.streamingText).toBe('')
    expect(store.chat.running).toBe(false)
    expect(assistantBubbles(store)).toHaveLength(1)
    expect(assistantBubbles(store)[0].incomplete).toBeUndefined()

    await vi.advanceTimersByTimeAsync(10_000)
    expect(assistantBubbles(store)).toHaveLength(1)
  })

  it('成功收尾后快照迟迟没有确认：草稿留到 4 秒兜底才清', async () => {
    const store = await startTurn('完整回答')
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {}))

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'completed' })
    mocks.streams[0].handlers.onDone?.()
    await vi.advanceTimersByTimeAsync(3500)
    expect(store.chat.streamingText).toBe('完整回答')

    await vi.advanceTimersByTimeAsync(1000)
    expect(store.chat.streamingText).toBe('')
    expect(store.chat.pendingIncomplete).toBe(false)
  })

  it('成功收尾的 4 秒兜底之内又发了新一条：旧计时不会清掉新一轮的实时草稿', async () => {
    const store = await startTurn('完整回答')
    const handlers = mocks.streams[0].handlers
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {}))
    handlers.onRunState?.({ turnRef: 'turn-1', state: 'completed' })
    handlers.onDone?.()
    await vi.advanceTimersByTimeAsync(1000)

    mocks.postChat.mockResolvedValue({ session_id: 's1', status: 'accepted', turn_ref: 'turn-2' })
    store.chat.outbox = [pendingEntry('cmid-2')]
    await store.flushOutbox()
    handlers.onDelta?.('新回答')
    await vi.advanceTimersByTimeAsync(5000)

    expect(store.chat.streamingText).toBe('新回答')
    expect(store.chat.running).toBe(true)
  })

  it('上一轮还在流式输出时又发了一条：实时草稿不会被“让位”逻辑清掉', async () => {
    const store = await startTurn('第一轮正在流出')

    mocks.postChat.mockResolvedValue({ session_id: 's1', status: 'accepted', turn_ref: 'turn-2' })
    store.chat.outbox = [pendingEntry('cmid-2')]
    await store.flushOutbox()

    expect(store.chat.streaming).toBe(true)
    expect(store.chat.streamingText).toBe('第一轮正在流出')
  })

  it('进行中的运行不看全局时间线：别的会话新落账的 assistant 消息不会收口正在流出的草稿', async () => {
    const store = await startTurn('正在流出')
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {}))
    mocks.getGlobalHistory.mockResolvedValue({
      messages: [{ event_id: 'evt-other', ts: nowIso(), role: 'assistant', content: '别的会话的回复' }, USER_MSG],
      has_more: false,
    })

    await store.refreshTimeline()

    expect(store.chat.running).toBe(true)
    expect(store.chat.streaming).toBe(true)
    expect(store.chat.streamingText).toBe('正在流出')
  })

  it('收口刷新在途时切换服务器：旧服务器的答案不泄漏进新连接，也不补发旧请求', async () => {
    const store = await startTurn('旧服务器 的半句')
    const inflight = deferred<unknown[]>()
    mocks.getHistoryRaw.mockImplementation(() => inflight.promise)
    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300) // 旧服务器的收口刷新已在途

    mocks.settings.serverBase = 'http://other.test:8800'
    mocks.getHistoryRaw.mockResolvedValue([])
    await store.reloadAll()
    mocks.getHistoryRaw.mockClear()
    inflight.resolve([USER_MSG, persistedIncomplete('旧服务器 的半句')])
    await vi.advanceTimersByTimeAsync(50)

    expect(store.chat.serverMessages).toEqual([])
    expect(store.chat.timeline).toEqual([])
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(store.chat.streamingText).toBe('')
    expect(mocks.getHistoryRaw).not.toHaveBeenCalled()
  })

  it('落账的未完成回复不是确认快照的最后一条（他端紧接着追问）：草稿照样收口，不和落账的那条并排成两个气泡', async () => {
    const store = await startTurn('半句')
    // 全局时间线不可用：只有会话快照能决定草稿的去留
    mocks.getGlobalHistory.mockRejectedValue(new ApiError('network', 0, '时间线断了'))
    mocks.getHistoryRaw.mockResolvedValue([
      USER_MSG,
      persistedIncomplete('半句'),
      { event_id: 'evt-user-2', ts: nowIso(), role: 'user', content: '另一端的追问', client_message_id: 'cmid-other' },
    ])

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    mocks.streams[0].handlers.onDone?.()
    await vi.advanceTimersByTimeAsync(10_000)

    expect(store.chat.pendingIncomplete).toBe(false)
    expect(store.chat.streamingText).toBe('')
    expect(assistantBubbles(store)).toEqual([
      expect.objectContaining({ key: 'evt:evt-assistant-1', content: '半句', incomplete: true }),
    ])
  })

  it('全局时间线里只有别的会话落账的 assistant 消息：不能收口待确认的草稿，本轮自己的回复要等本会话的快照', async () => {
    const store = await startTurn('半句')
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {})) // 会话快照还没回来
    mocks.getGlobalHistory.mockResolvedValue({
      messages: [{ event_id: 'evt-foreign', ts: nowIso(), role: 'assistant', content: '别的会话的接力回复' }, USER_MSG],
      has_more: false,
    })

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(1000)

    expect(store.chat.streamingText).toBe('半句')
    expect(store.chat.pendingIncomplete).toBe(true)
    expect(assistantBubbles(store).map((entry) => entry.content)).toEqual(['别的会话的接力回复', '半句'])
  })

  // 真实的快照和时间线里一定有本轮开始之前的旧消息：它们既不能当作本轮的回复，也不能挡住"没有回复"的确认
  const OLD_USER = {
    event_id: 'evt-old-user', ts: '2026-12-04T07:59:00Z', role: 'user', content: '以前的问题', client_message_id: 'cmid-old',
  }
  const OLD_ASSISTANT = { event_id: 'evt-old-assistant', ts: '2026-12-04T08:00:00Z', role: 'assistant', content: '以前的回答' }

  it('确认快照里只有本轮开始之前的旧 assistant 消息：不算本轮的回复，确认没有落账，清空未完成草稿', async () => {
    const store = await startTurn('没落账的半句')
    mocks.getHistoryRaw.mockResolvedValue([OLD_USER, OLD_ASSISTANT, USER_MSG])

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300)

    expect(store.chat.pendingIncomplete).toBe(false)
    expect(store.chat.streamingText).toBe('')
  })

  it('全局时间线里只有本轮开始之前的旧 assistant 消息（含上一次被停止的未完成回复）：不收口待确认的草稿', async () => {
    const store = await startTurn('半句')
    mocks.getHistoryRaw.mockImplementation(() => new Promise(() => {})) // 会话快照还没回来
    // 连停两次是常见情形：时间线里有更早那次停止落账的未完成回复，它带 incomplete 标记，
    // 只有"晚于本轮开始"这条才能把它和本轮自己的回复区分开
    const olderStopped = {
      event_id: 'evt-old-incomplete', ts: '2026-12-04T08:30:00Z', role: 'assistant', content: '上一次被停止的回答', incomplete: true,
    }
    mocks.getGlobalHistory.mockResolvedValue({
      messages: [USER_MSG, olderStopped, OLD_ASSISTANT, OLD_USER], // 新→旧
      has_more: false,
    })

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(1000)

    expect(store.chat.streamingText).toBe('半句')
    expect(store.chat.pendingIncomplete).toBe(true)
  })

  it('停止前发出的旧快照（末尾是上一轮的回复）在新一轮开始之后才返回：不复位新一轮的运行态', async () => {
    const store = await startTurn('旧草稿')
    const handlers = mocks.streams[0].handlers
    const stopTs = nowIso()
    const stale = deferred<unknown[]>()
    mocks.getHistoryRaw.mockImplementation(() => stale.promise)
    handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    handlers.onDone?.()
    await vi.advanceTimersByTimeAsync(300)

    mocks.postChat.mockResolvedValue({ session_id: 's1', status: 'accepted', turn_ref: 'turn-2' })
    store.chat.outbox = [pendingEntry('cmid-2')]
    await store.flushOutbox()
    handlers.onDelta?.('新回答')
    stale.resolve([USER_MSG, persistedIncomplete('旧草稿', stopTs)]) // 末尾那条早于新一轮的开始
    await vi.advanceTimersByTimeAsync(300)

    expect(store.chat.running).toBe(true)
    expect(store.chat.streamingText).toBe('新回答')
  })

  it('待确认期间又发了一条且新一轮的帧全丢：新一轮的起点不被“让位”清零，快照里出现它的回复仍能复位运行态', async () => {
    const store = await startTurn('旧草稿')
    const handlers = mocks.streams[0].handlers
    mocks.getHistoryRaw.mockRejectedValue(new ApiError('network', 0, '断网'))
    handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300) // 停止自己的刷新失败，草稿仍待确认
    expect(store.chat.pendingIncomplete).toBe(true)

    mocks.postChat.mockResolvedValue({ session_id: 's1', status: 'accepted', turn_ref: 'turn-2' })
    store.chat.outbox = [pendingEntry('cmid-2')]
    await store.flushOutbox() // 发送被接受：新一轮开始，旧草稿让位；新一轮的帧一个也没收到
    expect(store.chat.running).toBe(true)
    expect(store.chat.pendingIncomplete).toBe(false)

    await vi.advanceTimersByTimeAsync(1000)
    mocks.getHistoryRaw.mockReset()
    mocks.getHistoryRaw.mockResolvedValue([
      USER_MSG,
      { ...USER_MSG, event_id: 'evt-user-2', ts: nowIso(), client_message_id: 'cmid-2' },
      { event_id: 'evt-assistant-2', ts: nowIso(), role: 'assistant', content: '第二轮完整回答' },
    ])
    await store.refreshHistory()

    expect(store.chat.running).toBe(false)
  })

  it('停止前发出的旧快照里只有更早那次停止落账的未完成回复：不是本轮的回复，草稿保留，补发的新快照才换掉它', async () => {
    const store = await startTurn('半句')
    const stale = deferred<unknown[]>()
    const fresh = deferred<unknown[]>()
    mocks.getHistoryRaw.mockClear()
    mocks.getHistoryRaw
      .mockImplementationOnce(() => stale.promise)
      .mockImplementationOnce(() => fresh.promise)
    const inflight = store.refreshHistory() // 停止之前发出的请求

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300) // 停止自己的刷新并入这个在途请求
    stale.resolve([
      OLD_USER,
      { event_id: 'evt-old-incomplete', ts: '2026-12-04T08:30:00Z', role: 'assistant', content: '上一次被停止的回答', incomplete: true },
      USER_MSG,
    ])
    await inflight

    expect(store.chat.streamingText).toBe('半句')
    expect(store.chat.pendingIncomplete).toBe(true)

    fresh.resolve([USER_MSG, persistedIncomplete('半句')])
    await vi.advanceTimersByTimeAsync(0)

    expect(store.chat.streamingText).toBe('')
    expect(assistantBubbles(store).filter((entry) => entry.content === '半句')).toHaveLength(1)
  })

  it('停止前发出的旧快照里有本会话的接力投递消息（不是未完成回复，也不是最后一条）：不算本轮的回复，草稿保留到新快照', async () => {
    const store = await startTurn('半句')
    const stale = deferred<unknown[]>()
    const fresh = deferred<unknown[]>()
    mocks.getHistoryRaw.mockClear()
    mocks.getHistoryRaw
      .mockImplementationOnce(() => stale.promise)
      .mockImplementationOnce(() => fresh.promise)
    const inflight = store.refreshHistory() // 停止之前发出的请求

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'cancelled' })
    await vi.advanceTimersByTimeAsync(300) // 停止自己的刷新并入这个在途请求
    const relay = { event_id: 'evt-relay', ts: nowIso(), role: 'assistant', content: '接力投递的消息' }
    const other = {
      event_id: 'evt-user-2', ts: nowIso(), role: 'user', content: '另一端的追问', client_message_id: 'cmid-other',
    }
    stale.resolve([USER_MSG, relay, other])
    await inflight

    // 旧快照里的 assistant 消息是接力投递的，不是本轮落账的未完成回复：草稿不能提前让位
    expect(store.chat.streamingText).toBe('半句')
    expect(store.chat.pendingIncomplete).toBe(true)

    fresh.resolve([USER_MSG, persistedIncomplete('半句'), relay, other])
    await vi.advanceTimersByTimeAsync(0)

    expect(store.chat.streamingText).toBe('')
    expect(assistantBubbles(store).filter((entry) => entry.content === '半句')).toHaveLength(1)
  })

  // ── 后面某一轮模型调用失败、前面几轮已展示过文字：服务端把已展示的文字
  //    按未完成回复落账，紧接着落一条失败提示（消息视图带 execution_failed:true，客户端不需要
  //    这个键：它就是一条普通的 assistant 消息）。草稿由落账的那条换掉，提示紧跟在它后面 ──

  const NOTICE_TEXT = '【系统提示】模型调用失败，请稍后重试。'
  /** 失败提示：消息视图带 execution_failed:true，时间戳晚于未完成回复。 */
  function failureNotice() {
    return {
      event_id: 'evt-notice-1',
      ts: new Date(Date.now() + 1).toISOString(),
      role: 'assistant',
      content: NOTICE_TEXT,
      execution_failed: true,
    }
  }

  it('后面一轮模型调用失败：快照里落账的未完成回复换掉草稿（一个带标记的气泡），失败提示紧跟在它后面', async () => {
    const store = await startTurn('我去翻记录。')
    mocks.getHistoryRaw.mockResolvedValue([USER_MSG, persistedIncomplete('我去翻记录。'), failureNotice()])

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'failed' })
    mocks.streams[0].handlers.onDone?.()
    await vi.advanceTimersByTimeAsync(300)

    expect(store.chat.streamingText).toBe('')
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(store.chat.running).toBe(false)
    expect(assistantBubbles(store)).toEqual([
      expect.objectContaining({ key: 'evt:evt-assistant-1', content: '我去翻记录。', incomplete: true }),
      expect.objectContaining({ key: 'evt:evt-notice-1', content: NOTICE_TEXT }),
    ])
    expect(assistantBubbles(store)[1].incomplete).toBeUndefined()

    await vi.advanceTimersByTimeAsync(10_000) // 之后稳定：不会冒出第二个同文气泡
    expect(assistantBubbles(store).map((entry) => entry.key)).toEqual(['evt:evt-assistant-1', 'evt:evt-notice-1'])
  })

  it('同上，全局时间线先于会话快照返回：草稿就地收口，仍是一个带标记的气泡加失败提示，会话快照随后到达也不变', async () => {
    const store = await startTurn('我去翻记录。')
    const snapshot = deferred<unknown[]>()
    mocks.getHistoryRaw.mockImplementation(() => snapshot.promise)
    mocks.getGlobalHistory.mockResolvedValue({
      messages: [failureNotice(), persistedIncomplete('我去翻记录。'), USER_MSG], // 新→旧
      has_more: false,
    })

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'failed' })
    await vi.advanceTimersByTimeAsync(300)

    expect(store.chat.streamingText).toBe('')
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(assistantBubbles(store)).toEqual([
      expect.objectContaining({ key: 'evt:evt-assistant-1', content: '我去翻记录。', incomplete: true }),
      expect.objectContaining({ key: 'evt:evt-notice-1', content: NOTICE_TEXT }),
    ])

    // 会话快照随后才到：展示不再变化
    snapshot.resolve([USER_MSG, persistedIncomplete('我去翻记录。'), failureNotice()])
    await vi.advanceTimersByTimeAsync(0)
    expect(assistantBubbles(store).map((entry) => entry.key)).toEqual(['evt:evt-assistant-1', 'evt:evt-notice-1'])
  })

  it('快照里只落了失败提示、没有未完成回复：提示让草稿收口，只剩这条提示', async () => {
    const store = await startTurn('我去翻记录。')
    mocks.getHistoryRaw.mockResolvedValue([USER_MSG, failureNotice()])

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'failed' })
    await vi.advanceTimersByTimeAsync(300)

    expect(store.chat.streamingText).toBe('')
    expect(store.chat.pendingIncomplete).toBe(false)
    expect(assistantBubbles(store)).toEqual([
      expect.objectContaining({ key: 'evt:evt-notice-1', content: NOTICE_TEXT }),
    ])
  })
})

describe('单时间线客户端修正：翻页边界、锚点态、切服务器代际与运行态', () => {
  it('200 条最新快照不会污染向上翻页边界：第 51-100 条仍可加载，最旧消息最终可达', async () => {
    const messages = Array.from({ length: 250 }, (_, index) => ({
      event_id: `evt-${String(index + 1).padStart(3, '0')}`,
      ts: new Date(Date.UTC(2026, 0, 1) + index * 1000).toISOString(),
      role: index % 2 === 0 ? 'user' : 'assistant',
      content: `消息${index + 1}`,
    }))
    const starts: Record<string, number> = {
      'cursor-200': 150, 'cursor-150': 100, 'cursor-100': 50, 'cursor-50': 0,
    }
    mocks.getGlobalHistory.mockImplementation(async (_limit: number, before = '') => {
      if (!before) {
        return {
          messages: messages.slice(200, 250).reverse(),
          has_more: true,
          next_before: 'cursor-200',
        }
      }
      const start = starts[before]
      if (start === undefined) throw new Error(`unexpected cursor ${before}`)
      return {
        messages: messages.slice(start, start + 50).reverse(),
        has_more: start > 0,
        next_before: start > 0 ? `cursor-${start}` : null,
      }
    })
    // 最新 200 条快照（升序）：包含第一页 50 条和更早的 150 条
    mocks.getHistoryRaw.mockResolvedValueOnce({ messages: messages.slice(50, 250) })
    const store = await loadStore()

    await store.reloadAll()

    expect(store.chat.timeline.map((item) => item.eventId))
      .toEqual(messages.slice(200, 250).map((item) => item.event_id))
    expect(store.chat.timelineCursor).toBe('cursor-200')
    expect(store.chat.timelineHasMore).toBe(true)

    for (const expectedLength of [100, 150, 200, 250]) {
      expect(await store.loadOlderTimeline()).toBe(true)
      expect(store.chat.timeline).toHaveLength(expectedLength)
    }
    expect(store.chat.timeline[0].eventId).toBe('evt-001')
    expect(store.chat.timelineHasMore).toBe(false)
    expect(mocks.getGlobalHistory).toHaveBeenLastCalledWith(50, 'cursor-50')
  })

  it('锚点旧页：快照/时间线刷新与实时消息都不拼到旧页尾部，只保留回到最新提示', async () => {
    const store = await loadStore()
    await store.reloadAll()
    store.chat.timeline = [{
      eventId: 'evt-old', ts: '2026-01-01T10:00:00.000Z', role: 'user', content: '旧页内容',
    }]
    store.chat.timelineCursor = 'cursor-old'
    store.chat.timelineHasMore = true
    store.chat.jumpedAway = true
    store.chat.hasNewer = true

    const latest = {
      event_id: 'evt-latest-new', ts: '2026-01-03T10:00:00.000Z', role: 'assistant',
      content: '最新消息',
    }
    mocks.getHistoryRaw.mockResolvedValueOnce({ messages: [latest] })
    await store.refreshHistory()
    expect(store.chat.timeline.map((item) => item.eventId)).toEqual(['evt-old'])
    expect(store.chat.hasNewer).toBe(true)

    mocks.getGlobalHistory.mockResolvedValueOnce({
      messages: [latest], has_more: false, next_before: null,
    })
    await store.refreshTimeline()
    expect(store.chat.timeline.map((item) => item.eventId)).toEqual(['evt-old'])
    expect(store.chat.hasNewer).toBe(true)

    mocks.streams[0].handlers.onUserMessage?.({
      eventId: 'evt-live-user', ts: '2026-01-03T10:00:01.000Z', content: '他端实时消息', assets: [],
    })
    expect(store.chat.timeline.map((item) => item.eventId)).toEqual(['evt-old'])
    expect(store.chat.hasNewer).toBe(true)

    mocks.streams[0].handlers.onDelta?.('实时草稿')
    expect(store.chat.streamingText).toBe('')
    expect(store.chat.hasNewer).toBe(true)
  })

  it('POST 在途切服务器：旧响应和旧 flush 不污染新连接，新分区待发消息正常发出', async () => {
    const store = await loadStore()
    await store.reloadAll()
    const oldResponse = deferred<{ status: string; turn_ref?: string }>()
    mocks.postChat.mockReset()
    mocks.postChat.mockReturnValueOnce(oldResponse.promise)
    mocks.postChat.mockResolvedValueOnce({ status: 'accepted' })
    store.chat.outbox = [pendingEntry('cmid-old')]

    const oldFlush = store.flushOutbox()
    expect(mocks.postChat).toHaveBeenCalledTimes(1)

    const newBase = 'http://new.test:8800'
    const newToken = 'token-new'
    mocks.settings.serverBase = newBase
    mocks.settings.apiToken = newToken
    const { serverPartitionId } = await import('../src/core/outbox')
    const newKey = `mobile.outbox.${serverPartitionId(newBase, newToken)}`
    mocks.preferences.set(newKey, JSON.stringify([pendingEntry('cmid-new')]))
    mocks.getGlobalHistory.mockResolvedValue({ messages: [], has_more: false, next_before: null })
    mocks.getHistoryRaw.mockResolvedValue([])

    await store.reloadAll()
    await vi.advanceTimersByTimeAsync(0)
    expect(mocks.postChat).toHaveBeenCalledTimes(2)
    expect(mocks.postChat.mock.calls[1][0].client_message_id).toBe('cmid-new')
    expect(store.chat.running).toBe(false)
    expect(store.chat.runTurnRef).toBe('')

    // 旧服务器迟到的 POST 响应不得把新连接拉回运行态/覆盖 turn_ref
    oldResponse.resolve({ status: 'accepted', turn_ref: 'turn-old' })
    await oldFlush
    await vi.advanceTimersByTimeAsync(0)
    expect(store.chat.running).toBe(false)
    expect(store.chat.runTurnRef).toBe('')
    expect(store.chat.outbox.map((entry) => entry.clientMessageId)).toEqual(['cmid-new'])
  })

  it('他端 run_state 终态按 turn_ref 过滤：不清本端运行中的回合', async () => {
    const store = await startTurn('本端草稿')
    expect(store.chat.running).toBe(true)
    expect(store.chat.runTurnRef).toBe('turn-1')

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'other-turn', state: 'completed' })
    expect(store.chat.running).toBe(true)
    expect(store.chat.runTurnRef).toBe('turn-1')
    expect(store.chat.streamingText).toContain('本端草稿')

    mocks.streams[0].handlers.onRunState?.({ turnRef: 'turn-1', state: 'completed' })
    expect(store.chat.running).toBe(false)
  })

  it('他端回合没有 runTurnRef 时停止：先拉全局快照定位最新用户消息的 turn_ref 再 stop', async () => {
    const store = await loadStore()
    await store.reloadAll()
    store.chat.running = true
    store.chat.runTurnRef = ''
    mocks.getHistoryRaw.mockResolvedValueOnce([USER_MSG])
    mocks.stopChat.mockResolvedValueOnce({ status: 'accepted' })

    await store.stopCurrentRun()

    expect(mocks.getHistoryRaw).toHaveBeenCalledWith()
    expect(mocks.stopChat).toHaveBeenCalledWith('evt-user-1')
  })
})
describe('普通上滑翻页（hasNewer 只作提示）', () => {
  it('普通上滑后 hasNewer=true 不是锚点旧页：实时草稿、实时消息与快照仍正常合并', async () => {
    const store = await loadStore()
    await store.reloadAll()
    store.chat.timeline = [
      { eventId: 'evt-old', ts: '2026-01-01T10:00:00.000Z', role: 'user', content: '旧页内容' },
      { eventId: 'evt-new', ts: '2026-01-02T10:00:00.000Z', role: 'assistant', content: '最新内容' },
    ]
    store.chat.timelineCursor = 'cursor-old'
    store.chat.timelineHasMore = true
    store.chat.hasNewer = true
    store.chat.jumpedAway = false

    mocks.streams[0].handlers.onDelta?.('实时回答')
    expect(store.chat.streamingText).toBe('实时回答')

    mocks.streams[0].handlers.onUserMessage?.({
      eventId: 'evt-live', ts: '2026-01-03T10:00:00.000Z', content: '他端实时消息', assets: [],
    })
    expect(store.chat.timeline.some((item) => item.eventId === 'evt-live')).toBe(true)

    mocks.getHistoryRaw.mockResolvedValueOnce({
      messages: [{
        event_id: 'evt-snap', ts: '2026-01-03T10:01:00.000Z', role: 'assistant', content: '快照新消息',
      }],
    })
    await store.refreshHistory()
    expect(store.chat.timeline.some((item) => item.eventId === 'evt-snap')).toBe(true)
    expect(store.chat.hasNewer).toBe(true)
  })
})

describe('语音通话流式收尾与失败提示（真实状态机 + store 流程回归）', () => {
  it('VAD 停顿收尾后识别额度不足被服务端丢弃：不塞假消息、不卡思考、界面拿到具体额度原因', async () => {
    vi.useRealTimers()
    const store = await loadStore()
    await store.reloadAll()
    const { createCallMachine } = await import('../src/call/machine')
    const { useCallSession } = await import('../src/call/session')

    type ServerClose = { code: number; reason: string }
    class UplinkSocket {
      readyState = 0
      binaryType = 'arraybuffer'
      textSent: string[] = []
      closeCalls: ServerClose[] = []
      private listeners = new Map<string, Array<(ev: unknown) => void>>()

      constructor(public url: string) {}

      addEventListener(type: string, fn: (ev: unknown) => void): void {
        this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn])
      }

      removeEventListener(type: string, fn: (ev: unknown) => void): void {
        this.listeners.set(type, (this.listeners.get(type) ?? []).filter((f) => f !== fn))
      }

      emit(type: string, ev: unknown = {}): void {
        for (const fn of [...(this.listeners.get(type) ?? [])]) fn(ev)
      }

      open(): void {
        this.readyState = 1
        this.emit('open')
      }

      send(data: unknown): void {
        if (typeof data === 'string') this.textSent.push(data)
      }

      close(code = 1000, reason = ''): void {
        this.closeCalls.push({ code, reason })
        this.readyState = 3
      }

      serverMsg(payload: unknown): void {
        this.emit('message', { data: JSON.stringify(payload) })
      }

      serverClose(code: number, reason: string): void {
        this.readyState = 3
        this.emit('close', { code, reason })
      }
    }

    const uplinks: UplinkSocket[] = []
    let onCaptureFrame: ((pcm: Int16Array) => void) | null = null
    let downlinkHandlers: StreamHandlers = {}

    const machine = createCallMachine({
      createSession: (opts) => useCallSession({
        ...opts,
        discardOnAsrFailure: true,
        wsFactory: (url) => {
          const s = new UplinkSocket(url)
          uplinks.push(s)
          return s as unknown as WebSocket
        },
        captureFactory: ({ onFrame }) => {
          onCaptureFrame = onFrame
          return {
            sampleRate: { value: 16000 },
            start: async () => {},
            stop: async () => {},
          } as never
        },
      }),
      createDownlink: (handlers) => {
        downlinkHandlers = handlers
        return { connect() {}, dispose() {}, sendText: () => true }
      },
      player: {
        unlock() {}, resetCall() {}, stop() {},
        isPlaying: () => false,
        currentSpeechId: () => null,
        enqueue() {}, enqueueAsset() {}, markDone() {}, interrupt() {},
        wasStreamed: () => false,
        onIdle: () => () => {},
      } as never,
      onError: (message) => {
        store.chat.banner = message
      },
      refreshConversation: () => {},
    })

    try {
      const starting = machine.start()
      await vi.waitFor(() => expect(uplinks.length).toBe(1))
      uplinks[0].open()
      await starting
      expect(machine.state.value).toBe('listening')
      expect(new URL(uplinks[0].url).searchParams.get('on_asr_failure')).toBe('discard')

      // 真实麦克风 PCM 帧：先说 600ms 有声，再静音 1.2s 触发客户端 VAD 自动收尾
      const loud = new Int16Array(1600).fill(12000)
      const quiet = new Int16Array(1600)
      for (let i = 0; i < 6; i += 1) onCaptureFrame?.(loud)
      for (let i = 0; i < 12; i += 1) onCaptureFrame?.(quiet)

      await vi.waitFor(() => {
        expect(uplinks[0].textSent.some((t) => t.includes('"type":"end"'))).toBe(true)
      })
      expect(uplinks[0].closeCalls, '发出 end 后不得先关连接丢掉服务端的识别结果通知').toEqual([])
      expect(machine.state.value, '识别结果未落定前不得提前进入思考').toBe('listening')

      // 服务端整段识别命中额度/限流 → 丢弃、发原因并关闭
      uplinks[0].serverMsg({
        type: 'speech_notice', kind: 'asr', code: 'asr_quota_or_rate', message: '语音识别失败：额度不足或请求太频繁',
      })
      uplinks[0].serverClose(1000, 'asr_quota_or_rate')
      await vi.waitFor(() => expect(machine.state.value).toBe('idle'))

      expect(machine.error.value).toContain('额度')
      expect(store.chat.banner).toContain('额度')
      expect(store.chat.banner).not.toContain('(语音)')
      expect(mocks.postChat, '识别失败的语音绝不能转成用户消息发给 AI').not.toHaveBeenCalled()
      expect(store.chat.outbox).toHaveLength(0)
      expect(store.transcript.value.some((item) => item.content === '(语音)')).toBe(false)

      // 顺带验证非致命 TTS 提示帧在界面上有位置且不破坏后续状态
      expect(typeof downlinkHandlers.onSpeechNotice).toBe('function')
    } finally {
      machine.dispose()
    }
  })
})

