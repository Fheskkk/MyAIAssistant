// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const launch = vi.hoisted(() => ({
  initial: { route: 'chat', openRecord: false } as {
    route: 'chat' | 'accounting'; openRecord: boolean;
  },
  listener: null as null | ((intent: {
    route: 'chat' | 'accounting'; openRecord: boolean;
  }) => void),
}))

vi.mock('../src/launchRoute', () => ({
  getInitialLaunchRoute: vi.fn(async () => launch.initial),
  listenLaunchRoute: vi.fn(async (listener) => {
    launch.listener = listener
    return async () => {}
  }),
}))
vi.mock('../src/stores/settings', async () => {
  const { reactive } = await import('vue')
  return {
    settings: reactive({ serverBase: 'http://backend.test', apiToken: 'token' }),
    loadSettings: vi.fn(async () => {}),
  }
})
vi.mock('../src/stores/chat', () => ({ onAppActive: vi.fn(), reloadAll: vi.fn() }))
vi.mock('@capacitor/app', () => ({
  App: { addListener: vi.fn(async () => ({ remove: vi.fn() })) },
}))
vi.mock('../src/views/ChatView.vue', () => ({
  default: { template: '<div data-testid="chat-view">chat</div>' },
}))
vi.mock('../src/views/AccountingView.vue', () => ({
  default: { template: '<div data-testid="accounting-view">accounting</div>' },
}))
vi.mock('../src/views/SettingsView.vue', () => ({
  default: {
    props: ['forced'], emits: ['close'],
    template: '<div data-testid="settings-view">settings</div>',
  },
}))

import App from '../src/App.vue'
import { settings as state } from '../src/stores/settings'

async function flush(): Promise<void> {
  for (let i = 0; i < 8; i += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(App).mount(host)
  return host
}

beforeEach(() => {
  document.body.innerHTML = ''
  launch.initial = { route: 'chat', openRecord: false }
  launch.listener = null
  state.serverBase = 'http://backend.test'
})

describe('App launch view routing', () => {
  it('opens accounting directly from the accounting alias', async () => {
    launch.initial = { route: 'accounting', openRecord: false }
    const host = mount()
    await flush()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="chat-view"]')).toBeNull()
  })

  it('switches on hot-start route changes', async () => {
    const host = mount()
    await flush()
    expect(host.querySelector('[data-testid="chat-view"]')).toBeTruthy()
    expect(launch.listener).toBeTypeOf('function')
    launch.listener?.({ route: 'accounting', openRecord: false })
    await nextTick()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()
    launch.listener?.({ route: 'chat', openRecord: false })
    await nextTick()
    expect(host.querySelector('[data-testid="chat-view"]')).toBeTruthy()
  })

  it('keeps the first-setup return target until configuration is saved', async () => {
    launch.initial = { route: 'accounting', openRecord: false }
    state.serverBase = ''
    const host = mount()
    await flush()
    expect(host.querySelector('[data-testid="settings-view"]')).toBeTruthy()
    state.serverBase = 'http://backend.test'
    await flush()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()
  })
})
