import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  native: true,
  platform: 'android',
  getInitial: vi.fn(),
  addListener: vi.fn(),
  remove: vi.fn(),
}))

vi.mock('@capacitor/core', () => ({
  Capacitor: {
    isNativePlatform: () => mocks.native,
    getPlatform: () => mocks.platform,
  },
  registerPlugin: () => ({
    getInitial: mocks.getInitial,
    addListener: mocks.addListener,
  }),
}))

import {
  getInitialLaunchRoute,
  listenLaunchRoute,
  routeFromLaunchComponent,
} from '../src/launchRoute'

beforeEach(() => {
  vi.clearAllMocks()
  mocks.native = true
  mocks.platform = 'android'
  mocks.getInitial.mockResolvedValue({ route: 'chat' })
  mocks.addListener.mockResolvedValue({ remove: mocks.remove })
})

describe('launch route', () => {
  it('maps only the accounting alias to accounting; other entries stay chat', () => {
    expect(routeFromLaunchComponent('com.assistant.mobile.Accounting')).toBe('accounting')
    expect(routeFromLaunchComponent('.Accounting')).toBe('accounting')
    expect(routeFromLaunchComponent('com.assistant.mobile.IconDefault')).toBe('chat')
    expect(routeFromLaunchComponent('com.assistant.mobile.IconAi')).toBe('chat')
    expect(routeFromLaunchComponent('com.assistant.mobile.MainActivity')).toBe('chat')
    expect(routeFromLaunchComponent('')).toBe('chat')
  })

  it('reads the initial native route and falls back to chat', async () => {
    mocks.getInitial.mockResolvedValueOnce({ route: 'accounting', openRecord: true })
    await expect(getInitialLaunchRoute()).resolves.toEqual({
      route: 'accounting', openRecord: true,
    })
    mocks.getInitial.mockResolvedValueOnce({ route: 'unexpected' })
    await expect(getInitialLaunchRoute()).resolves.toEqual({
      route: 'chat', openRecord: false,
    })
    mocks.getInitial.mockRejectedValueOnce(new Error('unavailable'))
    await expect(getInitialLaunchRoute()).resolves.toEqual({
      route: 'chat', openRecord: false,
    })
  })

  it('uses chat outside Android and subscribes to new intent route changes', async () => {
    mocks.native = false
    await expect(getInitialLaunchRoute()).resolves.toEqual({
      route: 'chat', openRecord: false,
    })
    const off = await listenLaunchRoute(() => {})
    expect(mocks.addListener).not.toHaveBeenCalled()
    await off()

    mocks.native = true
    const onChange = vi.fn()
    const dispose = await listenLaunchRoute(onChange)
    expect(mocks.addListener).toHaveBeenCalledWith('routeChange', expect.any(Function))
    const listener = mocks.addListener.mock.calls[0][1]
    listener({ route: 'accounting', openRecord: true })
    expect(onChange).toHaveBeenCalledWith({ route: 'accounting', openRecord: true })
    await dispose()
    expect(mocks.remove).toHaveBeenCalledTimes(1)
  })
})
