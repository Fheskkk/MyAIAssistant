import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/client'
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
    lastSessionId: 's1',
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
    wsUrlFor: (base: string, _token: string, sessionId: string) =>
      `${base.replace(/^http/, 'ws')}/stream/${sessionId}`,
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

function confirmRequest(proposalId = 'prop_1', id = proposalId) {
  return {
    id,
    proposalId,
    scene: 'promote_to_permanent',
    question: '把临时资料「笔记.md」转入长期知识库吗？',
    options: ['确认', '取消'],
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((res) => {
    resolve = res
  })
  return { promise, resolve }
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
    lastSessionId: 's1',
  })
  mocks.updateSettings.mockImplementation(async (patch: Record<string, unknown>) => {
    Object.assign(mocks.settings, patch)
  })
  mocks.getHistoryRaw.mockResolvedValue([])
  mocks.getGlobalHistory.mockResolvedValue({
    messages: [],
    has_more: false,
    oldest_ts: null,
    oldest_id: null,
  })
  mocks.postInteractiveAction.mockResolvedValue({
    session_id: 's1',
    status: 'accepted',
    consumed: true,
    confirm: { proposal_id: 'prop_1', status: 'executed', message: '已确认并执行。' },
  })
})

afterEach(() => {
  vi.useRealTimers()
})

describe('确认卡终态（WS / POST 双通道）', () => {
  it('confirm_request 存下 proposal_id/scene，提交时原样带回', async () => {
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest('prop_9', 'prop_9'))

    expect(store.chat.confirmCard).toMatchObject({
      id: 'prop_9',
      proposalId: 'prop_9',
      scene: 'promote_to_permanent',
      status: null,
    })

    await store.respondConfirm(true)

    expect(mocks.postInteractiveAction).toHaveBeenCalledWith('s1', 'prop_9', true)
  })

  it('POST 返回 executed：按回执落终态，不立即关卡片，重复点按不再发请求', async () => {
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())

    await store.respondConfirm(true)

    expect(store.chat.confirmCard).toMatchObject({
      proposalId: 'prop_1',
      status: 'executed',
      message: '已确认并执行。',
      pending: false,
    })
    expect(store.chat.confirmBusy).toBe(false)

    await store.respondConfirm(true)
    expect(mocks.postInteractiveAction).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['rejected', '已拒绝，未执行任何改动。'],
    ['expired', '确认已超时，未执行任何改动。'],
    ['failed', '已确认但执行失败。'],
    ['unknown', '这条确认已失效或无法配对，未执行任何改动。'],
  ])('POST 返回 %s：卡片展示对应终态与文案', async (status, message) => {
    mocks.postInteractiveAction.mockResolvedValueOnce({
      session_id: 's1',
      status: 'accepted',
      consumed: true,
      confirm: { proposal_id: 'prop_1', status, message },
    })
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())

    await store.respondConfirm(false)

    expect(store.chat.confirmCard).toMatchObject({ status, message })
    expect(store.chat.confirmError).toBe('')
  })

  it('POST 的 confirm 缺 message 时用本地终态文案兜底', async () => {
    mocks.postInteractiveAction.mockResolvedValueOnce({
      session_id: 's1',
      status: 'accepted',
      confirm: { proposal_id: 'prop_1', status: 'expired' },
    })
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())

    await store.respondConfirm(true)

    expect(store.chat.confirmCard).toMatchObject({
      status: 'expired',
      message: '确认已超时，未执行任何改动。',
    })
  })

  it('WS confirm_result 按 proposal_id 更新卡片终态（含 failed/unknown）', async () => {
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())

    handlers.onConfirmResult?.({ id: 'prop_1', proposalId: 'prop_1', status: 'failed', message: '已确认但执行失败。' })

    expect(store.chat.confirmCard).toMatchObject({ status: 'failed', message: '已确认但执行失败。' })

    // 后到终态覆盖先到；不匹配的提案 id 静默忽略
    handlers.onConfirmResult?.({ id: 'prop_x', proposalId: 'prop_x', status: 'executed', message: '别的提案' })
    expect(store.chat.confirmCard).toMatchObject({ status: 'failed' })

    handlers.onConfirmResult?.({ id: 'prop_1', proposalId: 'prop_1', status: 'unknown', message: '已失效。' })
    expect(store.chat.confirmCard).toMatchObject({ status: 'unknown', message: '已失效。' })
  })

  it('同一终态重复到达不重复刷新卡片（终态幂等）', async () => {
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())
    handlers.onConfirmResult?.({ id: 'prop_1', proposalId: 'prop_1', status: 'rejected', message: '已拒绝。' })
    const first = store.chat.confirmCard

    handlers.onConfirmResult?.({ id: 'prop_1', proposalId: 'prop_1', status: 'rejected', message: '已拒绝。' })

    expect(store.chat.confirmCard).toBe(first)
  })

  it('WS 断线时 POST 响应仍能落终态（HTTP 兜底）', async () => {
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())
    handlers.onStatus?.('reconnecting')
    expect(store.chat.status).toBe('reconnecting')

    await store.respondConfirm(true)

    expect(store.chat.confirmCard).toMatchObject({ status: 'executed' })
  })

  it('POST 没有 confirm 回执（旧服务端）：卡片保持待确认，提示等回执，可再次提交', async () => {
    mocks.postInteractiveAction.mockResolvedValueOnce({ session_id: 's1', status: 'accepted', consumed: true })
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())

    await store.respondConfirm(true)

    expect(store.chat.confirmCard).toMatchObject({ status: null, pending: false })
    expect(store.chat.confirmError).toContain('等待服务端回执')

    await store.respondConfirm(true)
    expect(mocks.postInteractiveAction).toHaveBeenCalledTimes(2)
  })

  it('POST 的 confirm.status 为未知取值时不改卡片（按无回执处理）', async () => {
    mocks.postInteractiveAction.mockResolvedValueOnce({
      session_id: 's1',
      status: 'accepted',
      confirm: { proposal_id: 'prop_1', status: 'applied', message: '未来的状态' },
    })
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())

    await store.respondConfirm(true)

    expect(store.chat.confirmCard).toMatchObject({ status: null })
    expect(store.chat.confirmError).toContain('等待服务端回执')
  })

  it('请求失败保留卡片与错误提示（可重试）', async () => {
    mocks.postInteractiveAction.mockRejectedValueOnce(new ApiError('network', 0, '网络中断'))
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())

    await store.respondConfirm(true)

    expect(store.chat.confirmCard).toMatchObject({ status: null, pending: false })
    expect(store.chat.confirmError).toContain('确认发送失败')
    expect(store.chat.confirmBusy).toBe(false)
  })

  it('处理中重复点按不会重复发请求', async () => {
    const pending = deferred<{ session_id: string; status: string; confirm: Record<string, string> }>()
    mocks.postInteractiveAction.mockReturnValueOnce(pending.promise)
    const { store, handlers } = await bootOpen()
    handlers.onConfirmRequest?.(confirmRequest())

    const first = store.respondConfirm(true)
    const second = store.respondConfirm(true)

    expect(mocks.postInteractiveAction).toHaveBeenCalledTimes(1)
    expect(store.chat.confirmBusy).toBe(true)

    pending.resolve({ session_id: 's1', status: 'accepted', confirm: { proposal_id: 'prop_1', status: 'executed', message: '已确认并执行。' } })
    await Promise.all([first, second])

    expect(store.chat.confirmCard).toMatchObject({ status: 'executed' })
  })

  it('emotion 帧只留存标签供后续形象使用，不影响对话', async () => {
    const { store, handlers } = await bootOpen()

    handlers.onEmotion?.({ label: 'happy' })

    expect(store.chat.lastEmotion).toBe('happy')
    expect(store.chat.streaming).toBe(false)
  })
})
