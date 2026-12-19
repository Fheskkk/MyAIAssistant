import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api/client', () => ({
  ApiError: class ApiError extends Error {
    readonly kind: 'http' | 'network' = 'http'
    constructor(readonly status: number, message: string) {
      super(message)
      this.name = 'ApiError'
    }
  },
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

import { ApiError, apiRequest } from '../src/api/client'
import {
  defaultAvatarQueryError,
  defaultAvatarStatus,
  defaultAvatarUnsupported,
  disposeDefaultAvatar,
  ensureDefaultAvatar,
} from '../src/stores/defaultAvatar'

const mockedRequest = vi.mocked(apiRequest)

const ready = {
  state: 'ready',
  display_name: '日和',
  progress: { downloaded: 10, total: 10, percent: 100 },
  attempts: 0,
  max_attempts: 3,
  next_retry_at: null,
  error: null,
  reason: '',
  skipped: false,
  auto_activated: false,
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

beforeEach(() => {
  mockedRequest.mockReset()
  disposeDefaultAvatar()
})

afterEach(() => {
  disposeDefaultAvatar()
})

describe('启动 ensure', () => {
  it('多次触发（含并发）只发一次 ensure', async () => {
    mockedRequest.mockResolvedValue(ready)

    await Promise.all([ensureDefaultAvatar(), ensureDefaultAvatar()])
    await flush()
    await ensureDefaultAvatar()
    await flush()

    const ensureCalls = mockedRequest.mock.calls.filter(
      ([method, path]) => method === 'POST' && path === 'companion/default-avatar/ensure',
    )
    expect(ensureCalls).toHaveLength(1)
    expect(defaultAvatarStatus.value?.state).toBe('ready')
  })

  it('服务端 disabled/ready/skipped 都只是记录状态，不报错不打扰', async () => {
    for (const state of ['disabled', 'ready', 'skipped'] as const) {
      mockedRequest.mockReset()
      mockedRequest.mockResolvedValue({ ...ready, state })
      disposeDefaultAvatar()
      await ensureDefaultAvatar()
      await flush()
      expect(defaultAvatarStatus.value?.state).toBe(state)
      expect(defaultAvatarQueryError.value).toBe('')
      expect(defaultAvatarUnsupported.value).toBe(false)
    }
  })

  it('ensure 失败不抛出、不阻塞，其他功能不受影响', async () => {
    mockedRequest.mockRejectedValue(new Error('无法连接服务（网络错误）'))

    await expect(ensureDefaultAvatar()).resolves.toBeNull()
    expect(defaultAvatarStatus.value).toBeNull()
    expect(defaultAvatarQueryError.value).toBe('')

    // 失败后也不反复重试（启动只一次）
    await ensureDefaultAvatar()
    expect(mockedRequest).toHaveBeenCalledTimes(1)
  })

  it('旧后端 404 标记 unsupported，后续状态卡静默隐藏', async () => {
    mockedRequest.mockRejectedValue(new ApiError(404, '请求失败（HTTP 404）：not found'))

    await ensureDefaultAvatar()

    expect(defaultAvatarUnsupported.value).toBe(true)
    expect(defaultAvatarStatus.value).toBeNull()
  })

  it('尚未配置连接档案不算真实尝试，配置成功后可再 ensure 一次', async () => {
    mockedRequest.mockRejectedValueOnce(
      new Error('尚未配置连接档案：请先在设置中填写后端服务器地址'),
    )
    await ensureDefaultAvatar()

    mockedRequest.mockResolvedValueOnce(ready)
    await ensureDefaultAvatar()
    await flush()

    const ensureCalls = mockedRequest.mock.calls.filter(
      ([method, path]) => method === 'POST' && path === 'companion/default-avatar/ensure',
    )
    expect(ensureCalls).toHaveLength(2)
    expect(defaultAvatarStatus.value?.state).toBe('ready')
  })

  it('ensure 无状态体时补一次静默状态查询，不写查询错误', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'POST' && path === 'companion/default-avatar/ensure') return undefined
      if (method === 'GET' && path === 'companion/default-avatar/status') {
        return { ...ready, state: 'downloading', progress: { downloaded: 1, total: 4, percent: 25 } }
      }
      throw new Error(`unexpected ${method} ${path}`)
    })

    await ensureDefaultAvatar()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'companion/default-avatar/status')
    expect(defaultAvatarStatus.value?.state).toBe('downloading')
    expect(defaultAvatarQueryError.value).toBe('')
  })
})
