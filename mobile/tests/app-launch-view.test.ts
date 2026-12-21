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
    settings: reactive({
      serverBase: 'http://backend.test', apiToken: 'token', launchTab: 'chat',
    }),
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
    emits: [
      'open-settings', 'open-about', 'open-gallery', 'open-memory', 'open-knowledge', 'open-notes',
      'open-intentions',
    ],
    template: `<div data-testid="mine-view">
      <button data-testid="mock-settings" @click="$emit('open-settings')">settings</button>
      <button data-testid="mock-about" @click="$emit('open-about')">about</button>
      <button data-testid="mock-gallery" @click="$emit('open-gallery')">gallery</button>
      <button data-testid="mock-memory" @click="$emit('open-memory')">memory</button>
      <button data-testid="mock-knowledge" @click="$emit('open-knowledge')">knowledge</button>
      <button data-testid="mock-notes" @click="$emit('open-notes')">notes</button>
      <button data-testid="mock-intentions" @click="$emit('open-intentions')">intentions</button>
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
vi.mock('../src/views/MemoryView.vue', () => ({
  default: {
    emits: ['close', 'open-gallery'],
    template: `<div data-testid="memory-view">
      <button data-testid="mock-memory-close" @click="$emit('close')">close</button>
      <button data-testid="mock-memory-gallery" @click="$emit('open-gallery')">gallery</button>
    </div>`,
  },
}))
vi.mock('../src/views/KnowledgeView.vue', () => ({
  default: {
    emits: ['close'],
    template: `<div data-testid="knowledge-view">
      <button data-testid="mock-knowledge-close" @click="$emit('close')">close</button>
    </div>`,
  },
}))
vi.mock('../src/views/NotesView.vue', () => ({
  default: {
    emits: ['close'],
    template: `<div data-testid="notes-view">
      <button data-testid="mock-notes-close" @click="$emit('close')">close</button>
    </div>`,
  },
}))
vi.mock('../src/views/IntentionsView.vue', () => ({
  default: {
    emits: ['close', 'go-chat'],
    template: `<div data-testid="intentions-view">
      <button data-testid="mock-intentions-close" @click="$emit('close')">close</button>
      <button data-testid="mock-intentions-go-chat" @click="$emit('go-chat')">go-chat</button>
    </div>`,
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
  state.launchTab = 'chat'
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

  it('opens the memory overlay from mine and returns to the same tab', async () => {
    const host = mount()
    await flush()
    tabButton(host, 'mine').click()
    await flush()
    ;(host.querySelector('[data-testid="mock-memory"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="memory-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeNull()
    ;(host.querySelector('[data-testid="mock-memory-close"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="memory-view"]')).toBeNull()
    expect(tabButton(host, 'mine').getAttribute('aria-current')).toBe('page')
  })

  it('opens the read-only knowledge overlay from mine and returns to the same tab', async () => {
    const host = mount()
    await flush()
    tabButton(host, 'mine').click()
    await flush()
    ;(host.querySelector('[data-testid="mock-knowledge"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="knowledge-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeNull()
    ;(host.querySelector('[data-testid="mock-knowledge-close"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="knowledge-view"]')).toBeNull()
    expect(tabButton(host, 'mine').getAttribute('aria-current')).toBe('page')
  })

  it('opens the read-only intentions overlay from mine, hides tab bar and blocks swipe', async () => {
    const host = mount()
    await flush()
    tabButton(host, 'mine').click()
    await flush()
    ;(host.querySelector('[data-testid="mock-intentions"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="intentions-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeNull()

    // 覆盖层打开时左右滑不切换底层页签
    const pageHost = host.querySelector('.page-host') as HTMLElement
    dispatchTouch(pageHost, 'touchstart', 300, 200)
    dispatchTouch(pageHost, 'touchend', 100, 202)
    await flush()
    expect(host.querySelector('[data-testid="mine-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="chat-view"]')).toBeNull()

    ;(host.querySelector('[data-testid="mock-intentions-close"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="intentions-view"]')).toBeNull()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeTruthy()
    expect(tabButton(host, 'mine').getAttribute('aria-current')).toBe('page')
  })

  it('closes the intentions overlay and switches to the chat tab from its go-chat action', async () => {
    const host = mount()
    await flush()
    tabButton(host, 'mine').click()
    await flush()
    ;(host.querySelector('[data-testid="mock-intentions"]') as HTMLElement).click()
    await flush()
    ;(host.querySelector('[data-testid="mock-intentions-go-chat"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="intentions-view"]')).toBeNull()
    expect(host.querySelector('[data-testid="chat-view"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="app-tabbar"]')).toBeTruthy()
    expect(tabButton(host, 'chat').getAttribute('aria-current')).toBe('page')
  })

  it('keeps a single overlay when switching between intentions and other overlays', async () => {
    const cases: Array<[string, string]> = [
      ['mock-gallery', 'gallery-view'],
      ['mock-memory', 'memory-view'],
      ['mock-knowledge', 'knowledge-view'],
      ['mock-notes', 'notes-view'],
      ['mock-settings', 'settings-view'],
    ]
    const overlayIds = [
      'gallery-view', 'memory-view', 'knowledge-view', 'notes-view', 'intentions-view', 'settings-view',
    ]
    for (const [buttonId, viewId] of cases) {
      document.body.innerHTML = ''
      const host = mount()
      await flush()
      tabButton(host, 'mine').click()
      await flush()
      ;(host.querySelector('[data-testid="mock-intentions"]') as HTMLElement).click()
      await flush()
      expect(host.querySelector('[data-testid="intentions-view"]')).toBeTruthy()

      // 打开其他覆盖层：安排关闭，只剩新打开的那一层
      ;(host.querySelector(`[data-testid="${buttonId}"]`) as HTMLElement).click()
      await flush()
      expect(host.querySelector('[data-testid="intentions-view"]')).toBeNull()
      expect(host.querySelector(`[data-testid="${viewId}"]`)).toBeTruthy()
      expect(overlayIds.filter((id) => host.querySelector(`[data-testid="${id}"]`))).toEqual([viewId])

      if (viewId !== 'settings-view') {
        // 反向：从其他覆盖层切回安排，原覆盖层关闭，仍只有一层（设置层打开时不再切换）
        ;(host.querySelector('[data-testid="mock-intentions"]') as HTMLElement).click()
        await flush()
        expect(host.querySelector('[data-testid="intentions-view"]')).toBeTruthy()
        expect(host.querySelector(`[data-testid="${viewId}"]`)).toBeNull()
        expect(overlayIds.filter((id) => host.querySelector(`[data-testid="${id}"]`)))
          .toEqual(['intentions-view'])
      }
    }
  })
})

describe('App 冷启动首页与左右滑', () => {
  it('冷启动按设置的首页进入；没有显式 Alias 时不再固定进对话', async () => {
    state.launchTab = 'accounting'
    const host = mount()
    await flush()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()
    expect(tabButton(host, 'accounting').getAttribute('aria-current')).toBe('page')
  })

  it('账本 Alias/小部件意图优先于冷启动首页', async () => {
    state.launchTab = 'mine'
    launch.initial = { route: 'accounting', openRecord: true }
    const host = mount()
    await flush()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()
    expect(tabButton(host, 'accounting').getAttribute('aria-current')).toBe('page')
  })

  it('左右滑切换页签，且不破坏 KeepAlive 状态', async () => {
    const host = mount()
    await flush()
    const pageHost = host.querySelector('.page-host') as HTMLElement

    dispatchTouch(pageHost, 'touchstart', 300, 200)
    dispatchTouch(pageHost, 'touchend', 180, 204)
    await flush()
    expect(host.querySelector('[data-testid="accounting-view"]')).toBeTruthy()

    dispatchTouch(pageHost, 'touchstart', 180, 200)
    dispatchTouch(pageHost, 'touchend', 300, 198)
    await flush()
    expect(host.querySelector('[data-testid="chat-view"]')).toBeTruthy()
    expect(chatMounts.count).toBe(1)
  })
})

/** jsdom 没有 Touch 构造器：按处理器需要的最小字段派发事件。 */
function dispatchTouch(
  target: HTMLElement, type: 'touchstart' | 'touchend', x: number, y: number,
): void {
  const event = new Event(type, { bubbles: true })
  const touch = { clientX: x, clientY: y }
  Object.assign(event, type === 'touchstart'
    ? { touches: [touch], changedTouches: [touch] }
    : { touches: [], changedTouches: [touch] })
  target.dispatchEvent(event)
}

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
