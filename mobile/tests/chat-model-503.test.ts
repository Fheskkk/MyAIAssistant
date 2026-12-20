/**
 * POST /chat 503 model_not_configured：展示同一「缺模型」提示、按失败落定、
 * 不按网络错误自动重试、不重复插入用户消息；配置好后 ready=true 立即解除。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  getSetupStatus: vi.fn(),
  postChat: vi.fn(),
  settings: {
    serverBase: 'http://127.0.0.1:8800',
    apiToken: 'token',
    githubToken: '',
    lastSessionId: 's1',
  },
  updateSettings: vi.fn(async () => {}),
  preferences: new Map<string, string>(),
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return {
    ...actual,
    getSetupStatus: mocks.getSetupStatus,
    postChat: mocks.postChat,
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

vi.mock('../src/stores/brand', () => ({ loadBrand: vi.fn() }))

import { ApiError } from '../src/api/client'

function missingPayload() {
  return {
    schema_version: 1,
    ready: false,
    summary: '',
    required_missing: ['chat'],
    missing: [{
      role: 'chat', label: '对话模型', required: true, optional: false,
      state: 'missing', code: 'not_configured', reason: '', provider: '', model: '', fix: '',
    }],
    items: [],
    config: {},
    checked_at: '2026-12-20T10:00:00Z',
  }
}

function readyPayload() {
  return {
    schema_version: 1,
    ready: true,
    summary: '',
    required_missing: [],
    missing: [],
    items: [],
    config: {},
    checked_at: '2026-12-20T10:00:00Z',
  }
}

async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 12; i += 1) await Promise.resolve()
}

beforeEach(() => {
  vi.resetModules()
  vi.clearAllMocks()
  mocks.preferences.clear()
  vi.useFakeTimers()
  mocks.getSetupStatus.mockResolvedValue(missingPayload())
})

afterEach(() => {
  vi.useRealTimers()
})

describe('POST /chat 503 model_not_configured', () => {
  it('标失败不自动重试：只 POST 一次，用户消息只出现一条', async () => {
    mocks.postChat.mockRejectedValue(
      new ApiError('model-config', 503, '服务端还缺模型配置', 'model_not_configured', 'chat'),
    )
    const { chat, flushOutbox, transcript } = await import('../src/stores/chat')
    const { chatSendBlocked } = await import('../src/stores/setup')
    chat.currentSid = 's1'
    chat.outbox = [{
      clientMessageId: 'cmid-1',
      sessionId: 's1',
      text: '在缺模型时发的消息',
      createdAt: '2026-12-20T10:00:00',
      attempts: 0,
      state: 'pending',
    }]

    await flushOutbox()
    await flushMicrotasks()

    expect(mocks.postChat).toHaveBeenCalledTimes(1)
    expect(chat.outbox).toHaveLength(1)
    expect(chat.outbox[0]).toMatchObject({ clientMessageId: 'cmid-1', state: 'failed', attempts: 0 })
    // 不是网络错误：不走通用错误横幅，走同一条只读提示
    expect(chat.banner).toBe('')
    expect(chatSendBlocked.value).toBe(true)
    // 用户消息没有重复插入（时间线一条 + outbox 仍是同一条）
    const userEntries = transcript.value.filter((entry) => entry.role === 'user')
    expect(userEntries).toHaveLength(1)
    expect(userEntries[0].clientMessageId).toBe('cmid-1')

    // 退避窗口过去也不会自动重试
    await vi.advanceTimersByTimeAsync(120000)
    expect(mocks.postChat).toHaveBeenCalledTimes(1)
  })

  it('503 后先按缺对话模型提示；之后拉到 ready=true 立即解除', async () => {
    mocks.postChat.mockRejectedValue(
      new ApiError('model-config', 503, '服务端还缺模型配置', 'model_not_configured', 'chat'),
    )
    const { chat, flushOutbox } = await import('../src/stores/chat')
    const { chatSendBlocked, setupNotice, refreshSetupStatus } = await import('../src/stores/setup')
    chat.currentSid = 's1'
    chat.outbox = [{
      clientMessageId: 'cmid-2',
      sessionId: 's1',
      text: '你好',
      createdAt: '2026-12-20T10:00:00',
      attempts: 0,
      state: 'pending',
    }]

    await flushOutbox()
    await flushMicrotasks()

    expect(chatSendBlocked.value).toBe(true)
    expect(setupNotice.value?.tone).toBe('block')
    expect(setupNotice.value?.title).toContain('对话模型')

    // 模拟回前台/重连重新拉状态：服务端已配置好
    mocks.getSetupStatus.mockResolvedValue(readyPayload())
    await refreshSetupStatus()
    await flushMicrotasks()

    expect(chatSendBlocked.value).toBe(false)
    expect(setupNotice.value).toBeNull()
  })
})
