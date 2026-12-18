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

const chatMounts = vi.hoisted(() => ({ count: 0 }))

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
  }
})
vi.mock('../src/stores/chat', () => ({ onAppActive: vi.fn() }))
vi.mock('../src/stores/gallery', () => ({ importSharedFiles: vi.fn() }))
vi.mock('../src/gallery/share', () => ({
  readSharedImages: vi.fn(async () => []),
  listenSharedImages: vi.fn(async () => async () => {}),
}))
vi.mock('../src/call', async () => {
  const { ref } = await import('vue')
  return {
    call: {
      state: ref('idle'),
      error: ref(''),
      interrupted: ref(false),
      userText: ref(''),
      assistantText: ref(''),
      start: vi.fn(async () => {}),
      stop: vi.fn(),
      interrupt: vi.fn(),
    },
  }
})
vi.mock('@capacitor/app', () => ({
  App: { addListener: vi.fn(async () => ({ remove: vi.fn() })) },
}))
vi.mock('../src/views/ChatView.vue', async () => {
  const { onMounted } = await import('vue')
  return {
    default: {
      emits: ['open-settings', 'open-gallery'],
      setup() {
        onMounted(() => { chatMounts.count += 1 })
        return { chatMounts }
      },
      template: '<div data-testid="chat-view">chat {{ chatMounts.count }}</div>',
    },
  }
})
vi.mock('../src/views/AccountingView.vue', () => ({
  default: {
    props: ['openRecordRequest'],
    emits: ['close', 'openRecordConsumed'],
    template: '<div data-testid="accounting-view">accounting</div>',
  },
}))
vi.mock('../src/views/AvatarView.vue', () => ({
  default: {
    emits: ['go-chat', 'open-settings'],
    template: '<div data-testid="avatar-view">avatar</div>',
  },
}))
vi.mock('../src/views/MineView.vue', () => ({
  default: {
    emits: ['open-settings', 'open-about', 'open-gallery'],
    template: `<div data-testid="mine-view">
      <button data-testid="mock-settings" @click="$emit('open-settings')">settings</button>
      <button data-testid="mock-about" @click="$emit('open-about')">about</button>
      <button data-testid="mock-gallery" @click="$emit('open-gallery')">gallery</button>
    </div>`,
  },
}))
vi.mock('../src/views/GalleryView.vue', () => ({
  default: {
    emits: ['close'],
    template: '<div data-testid="gallery-view">gallery</div>',
  },
}))
vi.mock('../src/views/SettingsView.vue', () => ({
  default: {
    props: ['forced', 'focus'],
    emits: ['close'],
    template: '<div data-testid="settings-view" :data-focus="focus || \'\'">settings</div>',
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

function tabButton(host: HTMLElement, tab: string): HTMLElement {
  const button = host.querySelector(`[data-tab="${tab}"]`)
  expect(button).toBeTruthy()
  return button as HTMLElement
}

beforeEach(() => {
  document.body.innerHTML = ''
  launch.initial = { route: 'chat', openRecord: false }
  launch.listener = null
  state.serverBase = 'http://backend.test'
  chatMounts.count = 0
})

describe('App tabs and overlays', () => {
  it('renders four tabs and opens chat by default', async () => {
    const host = mount()
    await flush()
    const labels = [...host.querySelectorAll('.app-tab .tab-label')].map((el) => el.textContent)
    expect(labels).toEqual(['对话', '记账', '形象', '我的'])
    expect(host.querySelector('[data-testid="chat-view"]')).toBeTruthy()
    expect(tabButton(host, 'chat').getAttribute('aria-current')).toBe('page')
  })

  it('opens accounting directly from the accounting alias', async () => {
    launch.initial = { route: 'accounting', openRecord: false }
    const host = mount()
    await flush()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="chat-view"]')).toBeNull()
    expect(tabButton(host, 'accounting').getAttribute('aria-current')).toBe('page')
  })

  it('keeps the first-setup return target until configuration is saved', async () => {
    launch.initial = { route: 'accounting', openRecord: false }
    state.serverBase = ''
    const host = mount()
    await flush()
    expect(host.querySelector('[data-testid="settings-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeNull()
    state.serverBase = 'http://backend.test'
    await flush()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeTruthy()
  })

  it('keeps the chat view mounted across tab switches', async () => {
    const host = mount()
    await flush()
    expect(chatMounts.count).toBe(1)
    tabButton(host, 'accounting').click()
    await flush()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()
    tabButton(host, 'avatar').click()
    await flush()
    expect(host.querySelector('[data-testid="avatar-view"]')).toBeTruthy()
    tabButton(host, 'mine').click()
    await flush()
    expect(host.querySelector('[data-testid="mine-view"]')).toBeTruthy()
    tabButton(host, 'chat').click()
    await flush()
    expect(host.querySelector('[data-testid="chat-view"]')).toBeTruthy()
    // KeepAlive 复用同一个实例：草稿/滚动/流式不会因切页签丢失。
    expect(chatMounts.count).toBe(1)
  })

  it('opens settings full screen from mine and hides the tab bar', async () => {
    const host = mount()
    await flush()
    tabButton(host, 'mine').click()
    await flush()
    ;(host.querySelector('[data-testid="mock-settings"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="settings-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeNull()
  })

  it('opens the about section through the same settings page', async () => {
    const host = mount()
    await flush()
    tabButton(host, 'mine').click()
    await flush()
    ;(host.querySelector('[data-testid="mock-about"]') as HTMLElement).click()
    await flush()
    const settingsView = host.querySelector('[data-testid="settings-view"]') as HTMLElement
    expect(settingsView).toBeTruthy()
    expect(settingsView.getAttribute('data-focus')).toBe('about')
  })

  it('opens the gallery overlay from mine without leaving the tab', async () => {
    const host = mount()
    await flush()
    tabButton(host, 'mine').click()
    await flush()
    ;(host.querySelector('[data-testid="mock-gallery"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="gallery-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeNull()
  })
})

describe('App keyboard visibility', () => {
  it('hides the tab bar while the visual viewport shrinks', async () => {
    const listeners: Record<string, () => void> = {}
    const viewport = {
      height: 640,
      addEventListener: (type: string, listener: () => void) => { listeners[type] = listener },
      removeEventListener: vi.fn(),
    }
    Object.defineProperty(window, 'visualViewport', {
      configurable: true,
      value: viewport,
    })
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 640 })
    const host = mount()
    await flush()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeTruthy()
    viewport.height = 360
    listeners.resize?.()
    await nextTick()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeNull()
    viewport.height = 640
    listeners.resize?.()
    await nextTick()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeTruthy()
    delete (window as unknown as { visualViewport?: unknown }).visualViewport
  })
})
