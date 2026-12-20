import { createApp, nextTick } from 'vue'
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
import DefaultAvatarStatusCard from '../src/components/DefaultAvatarStatusCard.vue'
import {
  defaultAvatarStatus,
  disposeDefaultAvatar,
  type DefaultAvatarStatus,
} from '../src/stores/defaultAvatar'

const mockedRequest = vi.mocked(apiRequest)

let mounted: ReturnType<typeof createApp> | null = null

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(DefaultAvatarStatusCard, { pollIntervalMs: 2000 })
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  await nextTick()
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
  await nextTick()
}

function makeStatus(overrides: Partial<DefaultAvatarStatus> = {}): DefaultAvatarStatus {
  return {
    state: 'downloading',
    display_name: '日和',
    avatar_id: 'hiyori',
    progress: { downloaded: 256, total: 1024, percent: 25 },
    attempts: 0,
    max_attempts: 3,
    next_retry_at: null,
    error: null,
    reason: '',
    skipped: false,
    auto_activated: false,
    removed_by_user: false,
    ...overrides,
  }
}

function text(host: HTMLElement, testId: string): string {
  return host.querySelector(`[data-testid="${testId}"]`)?.textContent ?? ''
}

beforeEach(() => {
  mockedRequest.mockReset()
  disposeDefaultAvatar()
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  disposeDefaultAvatar()
  vi.useRealTimers()
})

describe('内置形象下载状态卡', () => {
  it('下载中显示进度条与百分比，不出现重试/跳过', async () => {
    mockedRequest.mockResolvedValue(makeStatus())

    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="default-avatar-card"]')).not.toBeNull()
    expect(text(host, 'default-avatar-title')).toContain('正在下载内置形象「日和」')
    expect(text(host, 'default-avatar-progress-text')).toContain('25%')
    expect(text(host, 'default-avatar-progress-text')).toContain('256 B')
    const bar = host.querySelector('[data-testid="default-avatar-progress-bar"]') as HTMLElement
    expect(bar.style.width).toBe('25%')
    expect(host.querySelector('[data-testid="default-avatar-retry"]')).toBeNull()
    expect(host.querySelector('[data-testid="default-avatar-skip"]')).toBeNull()
  })

  it('失败显示可读原因与重试/跳过按钮，重试后回到下载中', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/default-avatar/status') {
        return makeStatus({
          state: 'failed',
          error: { code: 'checksum_mismatch', message: 'sha256 mismatch' },
          attempts: 1,
          max_attempts: 3,
          next_retry_at: new Date(Date.now() + 60_000).toISOString(),
        })
      }
      if (method === 'POST' && path === 'companion/default-avatar/retry') {
        return makeStatus({ state: 'downloading', progress: { downloaded: 0, total: 1024, percent: 0 } })
      }
      throw new Error(`unexpected ${method} ${path}`)
    })

    const host = mount()
    await flush()

    expect(text(host, 'default-avatar-failure')).toContain('文件校验失败')
    expect(text(host, 'default-avatar-subtitle')).toContain('已尝试 1 次')
    expect(text(host, 'default-avatar-next-retry')).toContain('自动重试')

    const retry = host.querySelector('[data-testid="default-avatar-retry"]') as HTMLButtonElement
    retry.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'companion/default-avatar/retry')
    expect(text(host, 'default-avatar-title')).toContain('正在下载')
    expect(host.querySelector('[data-testid="default-avatar-retry"]')).toBeNull()
  })

  it('失败时点「跳过」调用 skip，并显示已跳过可重新下载', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/default-avatar/status') {
        return makeStatus({ state: 'failed', error: { code: 'network_error', message: '' } })
      }
      if (method === 'POST' && path === 'companion/default-avatar/skip') {
        return makeStatus({ state: 'skipped', skipped: true, progress: null })
      }
      throw new Error(`unexpected ${method} ${path}`)
    })

    const host = mount()
    await flush()
    expect(text(host, 'default-avatar-failure')).toContain('网络不可达')

    const skip = host.querySelector('[data-testid="default-avatar-skip"]') as HTMLButtonElement
    skip.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'companion/default-avatar/skip')
    expect(text(host, 'default-avatar-subtitle')).toContain('已跳过，可手动重新下载')
    expect(host.querySelector('[data-testid="default-avatar-redownload"]')).not.toBeNull()
  })

  it('已跳过状态点「重新下载」调用 retry', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/default-avatar/status') {
        return makeStatus({ state: 'skipped', skipped: true, progress: null })
      }
      if (method === 'POST' && path === 'companion/default-avatar/retry') {
        return makeStatus({ state: 'downloading' })
      }
      throw new Error(`unexpected ${method} ${path}`)
    })

    const host = mount()
    await flush()

    expect(text(host, 'default-avatar-subtitle')).toContain('已跳过，可手动重新下载')
    const redownload = host.querySelector(
      '[data-testid="default-avatar-redownload"]',
    ) as HTMLButtonElement
    redownload.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'companion/default-avatar/retry')
    expect(text(host, 'default-avatar-title')).toContain('正在下载')
  })

  it('已就绪且 auto_activated 时如实展示，且不触发任何形象切换', async () => {
    mockedRequest.mockResolvedValue(
      makeStatus({
        state: 'ready',
        progress: { downloaded: 1024, total: 1024, percent: 100 },
        auto_activated: true,
      }),
    )

    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="default-avatar-card"]')).not.toBeNull()
    expect(text(host, 'default-avatar-auto-activated')).toContain('auto_activated')
    const activationCalls = mockedRequest.mock.calls.filter(([, path]) =>
      String(path).includes('/activate'),
    )
    expect(activationCalls).toHaveLength(0)
  })

  it('已就绪但未自动激活、disabled、idle 都不渲染状态卡', async () => {
    for (const state of ['ready', 'disabled', 'idle'] as const) {
      mockedRequest.mockReset()
      mockedRequest.mockResolvedValue(makeStatus({ state, progress: null }))
      const host = mount()
      await flush()
      expect(host.querySelector('[data-testid="default-avatar-card"]')).toBeNull()
      mounted?.unmount()
      mounted = null
      document.body.innerHTML = ''
      disposeDefaultAvatar()
    }
  })

  it('旧后端 404 时静默隐藏，不显示错误提示', async () => {
    mockedRequest.mockRejectedValue(new ApiError(404, '请求失败（HTTP 404）：not found'))

    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="default-avatar-card"]')).toBeNull()
    expect((host.textContent ?? '')).not.toContain('404')
  })

  it('下载中按 2s 间隔低频轮询，进入就绪后自动停止', async () => {
    vi.useFakeTimers()
    let pollCount = 0
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method !== 'GET' || path !== 'companion/default-avatar/status') {
        throw new Error(`unexpected ${method} ${path}`)
      }
      pollCount += 1
      if (pollCount === 1) return makeStatus()
      return makeStatus({ state: 'ready', auto_activated: true, progress: null })
    })

    const host = mount()
    await flush()
    expect(pollCount).toBe(1)

    await vi.advanceTimersByTimeAsync(2000)
    await flush()
    expect(pollCount).toBe(2)
    expect(text(host, 'default-avatar-auto-activated')).toContain('auto_activated')

    await vi.advanceTimersByTimeAsync(6000)
    await flush()
    expect(pollCount).toBe(2)
  })

  it('离开设置页（组件卸载）即停止轮询', async () => {
    vi.useFakeTimers()
    let pollCount = 0
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method !== 'GET' || path !== 'companion/default-avatar/status') {
        throw new Error(`unexpected ${method} ${path}`)
      }
      pollCount += 1
      return makeStatus()
    })

    mount()
    await flush()
    expect(pollCount).toBe(1)

    mounted?.unmount()
    mounted = null
    await vi.advanceTimersByTimeAsync(8000)
    await flush()
    expect(pollCount).toBe(1)
  })

  it('用户删除内置形象后显示恢复入口，而不是普通重新下载', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method !== 'GET' || path !== 'companion/default-avatar/status') {
        throw new Error(`unexpected ${method} ${path}`)
      }
      return makeStatus({
        state: 'skipped',
        reason: 'deleted_by_user',
        skipped: true,
        removed_by_user: true,
      })
    })

    const host = mount()
    await flush()
    expect(text(host, 'default-avatar-title')).toContain('已删除')
    expect(text(host, 'default-avatar-subtitle')).toContain('不会自动下载')
    const restore = host.querySelector('[data-testid="default-avatar-restore"]')
    expect(restore?.textContent).toContain('恢复默认形象')
    expect(host.querySelector('[data-testid="default-avatar-redownload"]')).toBeNull()
  })
})
