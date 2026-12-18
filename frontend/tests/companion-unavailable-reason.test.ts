import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { apiRequestMock } = vi.hoisted(() => ({ apiRequestMock: vi.fn() }))

vi.mock('../src/api/client', () => {
  class ApiError extends Error {
    status: number
    constructor(message: string, status = 0) {
      super(message)
      this.status = status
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
    vi.restoreAllMocks()
  })

  it('keeps a displayable reason when runtime load fails', async () => {
    await initCompanion()
    expect(companionAvailability.value).toBe('unavailable')
    expect(companionUnavailableReason.value).toContain('运行库')
  })
})
