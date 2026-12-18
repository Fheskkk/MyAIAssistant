// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * UI2（安卓）消息查找的交互收口：
 * - 跳转后停在目标消息（不被 entries 变化拉回底部）；
 * - has_newer 驱动「回到最新」；
 * - 命中超过上限时的计数文案；
 * - 旧服务端 404 的升级文案。
 */

const mocks = vi.hoisted(() => ({
  getHistoryAtAnchor: vi.fn(),
  getGlobalHistory: vi.fn(),
  searchHistory: vi.fn(),
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return {
    ...actual,
    getHistoryAtAnchor: mocks.getHistoryAtAnchor,
    getGlobalHistory: mocks.getGlobalHistory,
    searchHistory: mocks.searchHistory,
  }
})

vi.mock('../src/stores/settings', async () => {
  const { reactive } = await import('vue')
  return {
    settings: reactive({ serverBase: 'http://assistant.test', apiToken: 't', githubToken: '', lastSessionId: '' }),
    updateSettings: vi.fn(async () => {}),
  }
})
vi.mock('../src/stores/brand', async () => {
  const { reactive } = await import('vue')
  return {
    loadBrand: vi.fn(),
    avatars: reactive({ ai: '', user: '' }),
    brand: reactive({ ai_name: 'AI', user_name: '我' }),
  }
})
vi.mock('../src/call', () => ({
  call: {
    state: { value: 'idle' },
    error: { value: '' },
    userText: { value: '' },
    assistantText: { value: '' },
    start: vi.fn(),
    stop: vi.fn(),
    interrupt: vi.fn(),
  },
}))
vi.mock('@capacitor/app', () => ({
  App: { addListener: vi.fn(async () => ({ remove: vi.fn() })) },
}))

import ChatView from '../src/views/ChatView.vue'
import { ApiError } from '../src/api/client'
import { chat } from '../src/stores/chat'

async function flush(): Promise<void> {
  for (let i = 0; i < 10; i += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(ChatView).mount(host)
  return host
}

async function openAndSearch(host: HTMLElement, text: string): Promise<void> {
  const entry = host.querySelector('[data-testid="chat-search-entry"]') as HTMLButtonElement
  entry.dispatchEvent(new Event('click'))
  await flush()
  const input = host.querySelector('[data-testid="mobile-search-input"]') as HTMLInputElement
  input.value = text
  input.dispatchEvent(new Event('input'))
  await flush()
  input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
  await flush()
}

beforeEach(() => {
  document.body.innerHTML = ''
  mocks.getHistoryAtAnchor.mockReset()
  mocks.getGlobalHistory.mockReset()
  mocks.searchHistory.mockReset()
  Object.assign(chat, {
    currentSid: 's1',
    status: 'open',
    timeline: [],
    outbox: [],
    streaming: false,
    streamingText: '',
    pendingIncomplete: false,
    running: false,
    runTurnRef: '',
    banner: '',
    authError: false,
    confirmCard: null,
    jumpedAway: false,
    hasNewer: false,
  })
})

describe('安卓消息查找：跳转落点与文案', () => {
  it('跳转后停在目标消息：滚动到目标，并且新条目到达时不把视图拉回底部', async () => {
    mocks.searchHistory.mockResolvedValue({
      total: 1,
      items: [{
        event_id: 'evt_old', ts: '2026-12-01T09:00:00+08:00', role: 'user',
        excerpt: '很久以前', before: [], after: [],
      }],
    })
    mocks.getHistoryAtAnchor.mockResolvedValue({
      messages: [{
        event_id: 'evt_old', ts: '2026-12-01T09:00:00+08:00', role: 'user', content: '很久以前的一条',
      }],
      has_more: false,
      next_before: null,
      total: 3,
      has_newer: true,
    })

    // 监视 scrollTop 写入：跳转后不应再出现「滚到底」的写入
    const descriptor = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTop')!
    const scrollSets: number[] = []
    Object.defineProperty(Element.prototype, 'scrollTop', {
      configurable: true,
      get() { return descriptor.get!.call(this) },
      set(value: number) { scrollSets.push(value); descriptor.set!.call(this, value) },
    })
    const scrolled: string[] = []
    const scrollIntoView = vi.fn(function (this: HTMLElement) {
      scrolled.push(this.dataset.key ?? '')
    })
    Object.defineProperty(Element.prototype, 'scrollIntoView', {
      configurable: true, writable: true, value: scrollIntoView,
    })

    try {
      const host = mount()
      await flush()
      await openAndSearch(host, '很久')

      const hit = host.querySelector('.search-hit') as HTMLButtonElement
      hit.dispatchEvent(new Event('click'))
      await flush()

      // 浮层关闭、目标消息被滚动定位、回到最新显形
      expect(host.querySelector('.search-overlay')).toBeNull()
      expect(scrolled).toContain('evt:evt_old')
      expect(chat.hasNewer).toBe(true)
      const latest = host.querySelector('[data-testid="chat-return-latest"]')
      expect(latest, 'has_newer=true 时应给「回到最新」').not.toBeNull()

      // 新条目到达（流式/他端）：跟随已解除，不应再滚到底
      scrollSets.length = 0
      chat.timeline = [
        ...chat.timeline,
        { eventId: 'evt_new', ts: '2026-12-02T09:00:00+08:00', role: 'assistant', content: '新回复' },
      ] as typeof chat.timeline
      await flush()
      expect(scrollSets, '跳转后不应被 entries 变化拉回底部').toHaveLength(0)
    } finally {
      Object.defineProperty(Element.prototype, 'scrollTop', descriptor)
      delete (Element.prototype as unknown as Record<string, unknown>).scrollIntoView
    }
  })

  it('跳转失败：浮层不关，错误留在原位', async () => {
    mocks.searchHistory.mockResolvedValue({
      total: 1,
      items: [{
        event_id: 'evt_gone', ts: '2026-12-01T09:00:00+08:00', role: 'user',
        excerpt: '已经不在了', before: [], after: [],
      }],
    })
    mocks.getHistoryAtAnchor.mockRejectedValue(new Error('anchor 不存在'))

    const host = mount()
    await flush()
    await openAndSearch(host, '不在')
    const hit = host.querySelector('.search-hit') as HTMLButtonElement
    hit.dispatchEvent(new Event('click'))
    await flush()

    const overlay = host.querySelector('.search-overlay')
    expect(overlay, '失败时浮层应留在原位给提示').not.toBeNull()
    expect(overlay?.textContent ?? '').toContain('无法定位这条消息')
  })

  it('命中超过显示上限：文案讲清只显示前 M 条', async () => {
    mocks.searchHistory.mockResolvedValue({
      total: 87,
      items: Array.from({ length: 2 }, (_, index) => ({
        event_id: `evt_${index}`, ts: '2026-12-01T09:00:00+08:00', role: 'user',
        excerpt: '天气', before: [], after: [],
      })),
    })

    const host = mount()
    await flush()
    await openAndSearch(host, '天气')

    const text = host.textContent ?? ''
    expect(text).toContain('共 87 条')
    expect(text).toContain('显示前 2 条')
    expect(text).toContain('请缩小关键词')
  })

  it('旧服务端 404：提示升级服务端（不冒充没找到）', async () => {
    mocks.searchHistory.mockRejectedValue(new ApiError('http', 404, 'Not Found'))

    const host = mount()
    await flush()
    await openAndSearch(host, '天气')

    expect(host.textContent).toContain('服务端不支持搜索，请升级服务端')
    expect(host.querySelector('[data-testid="mobile-search-empty"]')).toBeNull()
  })
})
