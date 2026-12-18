import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  native: true,
  platform: 'android',
  get: vi.fn(),
  set: vi.fn(),
}))

vi.mock('@capacitor/core', () => ({
  Capacitor: {
    isNativePlatform: () => mocks.native,
    getPlatform: () => mocks.platform,
  },
  registerPlugin: () => ({ get: mocks.get, set: mocks.set }),
}))

describe('安卓 APP 图标桥接', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.native = true
    mocks.platform = 'android'
    mocks.get.mockResolvedValue({ choice: 'default' })
    mocks.set.mockResolvedValue({})
  })

  it('仅在安卓原生壳内支持图标切换', async () => {
    const { appIconSupported } = await import('../src/appIcon')
    expect(appIconSupported()).toBe(true)

    mocks.native = false
    mocks.platform = 'web'
    expect(appIconSupported()).toBe(false)
  })

  it('把 AI 头像选择交给原生组件别名切换', async () => {
    const { applyAppIconChoice } = await import('../src/appIcon')

    await applyAppIconChoice('ai')

    expect(mocks.set).toHaveBeenCalledWith({ choice: 'ai' })
  })

  it('读取当前桌面别名，非法值回退出厂图标', async () => {
    const { getAppIconChoice } = await import('../src/appIcon')

    await expect(getAppIconChoice()).resolves.toBe('default')
    mocks.get.mockResolvedValueOnce({ choice: 'ai' })
    await expect(getAppIconChoice()).resolves.toBe('ai')
    mocks.get.mockResolvedValueOnce({ choice: 'unexpected' })
    await expect(getAppIconChoice()).resolves.toBe('default')
  })
})
