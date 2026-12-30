import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { apiRequestMock } = vi.hoisted(() => ({ apiRequestMock: vi.fn() }))

vi.mock('../src/api/client', () => {
  class ApiError extends Error {
    status: number
    detail?: unknown
    body?: Record<string, unknown>
    constructor(message: string, status = 0, body?: Record<string, unknown>) {
      super(message)
      this.status = status
      this.body = body
    }
  }
  return {
    ApiError,
    apiRequest: (...args: unknown[]) => apiRequestMock(...args),
    authHeaders: () => undefined,
    currentApiBase: () => 'https://backend.test',
    joinUrl: (base: string, path: string) => `${base}/${path}`,
    noteUnauthorized: () => undefined,
  }
})

vi.mock('../src/companion/runtime', () => ({
  CompanionRuntime: class {
    async load(): Promise<null> {
      throw new Error('companion_core_missing: Cubism Core 脚本加载失败')
    }
    dispose(): void {}
  },
}))

import {
  companionAvailability,
  companionUnavailableReason,
  disposeCompanion,
  initCompanion,
} from '../src/stores/companion'
import { ApiError } from '../src/api/client'

describe('companion unavailable reason', () => {
  beforeEach(() => {
    disposeCompanion()
    apiRequestMock.mockReset()
    apiRequestMock.mockResolvedValue({
      id: 'alpha',
      display_name: '阿尔法',
      model_dir: 'alpha',
      model_entry: 'index.model3.json',
      canvas: { scale: 1, x: 0, y: 0 },
      params: {},
      states: { idle: { group: 'Idle', index: 0 } },
      emotions: {},
      hit_areas: [],
      model_url: '/companion/avatars/alpha/files/',
    })
  })

  afterEach(() => {
    disposeCompanion()
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('keeps a displayable reason when runtime load fails', async () => {
    await initCompanion()
    expect(companionAvailability.value).toBe('unavailable')
    expect(companionUnavailableReason.value).toContain('形象显示组件')
  })

  it('新错误契约下按错误体 error 判定 companion_disabled：永久缺席且不再重试', async () => {
    vi.useFakeTimers()
    apiRequestMock.mockRejectedValueOnce(new ApiError(
      '请求失败（HTTP 503）：形象功能已关闭',
      503,
      { error: 'companion_disabled', detail: '形象功能已关闭' },
    ))
    await initCompanion()

    expect(companionAvailability.value).toBe('disabled')
    expect(apiRequestMock).toHaveBeenCalledTimes(1)

    await vi.advanceTimersByTimeAsync(31000)
    expect(apiRequestMock, '声明式缺席不排重试').toHaveBeenCalledTimes(1)
  })

  it('503 但不是 companion_disabled：仍按瞬时失败静默退避重试', async () => {
    vi.useFakeTimers()
    apiRequestMock.mockRejectedValueOnce(new ApiError(
      '请求失败（HTTP 503）：形象服务暂不可用',
      503,
      { error: 'companion_unavailable', detail: '形象服务暂不可用' },
    ))
    await initCompanion()

    expect(companionAvailability.value).toBe('disabled')
    expect(apiRequestMock).toHaveBeenCalledTimes(1)

    await vi.advanceTimersByTimeAsync(2000)
    expect(apiRequestMock).toHaveBeenCalledTimes(2)
  })
})
