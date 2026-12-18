// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 对话页上的“未完成”标记与打字光标。
 * 用真实的 chat store 状态驱动真实的 ChatView，只断言渲染出来的 DOM；
 * 状态如何转换由 chat-store.test.ts 守护。
 */

vi.mock('../src/stores/settings', async () => {
  const { reactive } = await import('vue')
  return {
    settings: reactive({ serverBase: '', apiToken: '', githubToken: '', lastSessionId: '' }),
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
import { chat } from '../src/stores/chat'

async function flush(): Promise<void> {
  for (let i = 0; i < 8; i += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(ChatView).mount(host)
  return host
}

function assistantRows(host: HTMLElement): HTMLElement[] {
  return Array.from(host.querySelectorAll<HTMLElement>('.msg.assistant'))
}

beforeEach(() => {
  document.body.innerHTML = ''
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
  })
})

describe('ChatView 的“未完成”标记与打字光标', () => {
  it('已停止、等快照收口的草稿：显示“未完成”，不再闪烁打字光标', async () => {
    chat.streamingText = '半句'
    chat.pendingIncomplete = true

    const host = mount()
    await flush()

    const rows = assistantRows(host)
    expect(rows).toHaveLength(1)
    expect(rows[0].querySelector('.incomplete-badge')?.textContent).toBe('未完成')
    expect(rows[0].querySelector('.cursor')).toBeNull()
  })

  it('进行中的流式草稿：有打字光标，没有“未完成”标记', async () => {
    chat.running = true
    chat.streaming = true
    chat.streamingText = '正在输入'

    const host = mount()
    await flush()

    const rows = assistantRows(host)
    expect(rows).toHaveLength(1)
    expect(rows[0].querySelector('.cursor')).not.toBeNull()
    expect(rows[0].querySelector('.incomplete-badge')).toBeNull()
  })

  it('刷新后从服务端回来的未完成回复显示“未完成”，正常回复没有', async () => {
    chat.timeline = [
      { eventId: 'evt-1', ts: '2026-12-04T09:00:02Z', role: 'assistant', content: '残篇', incomplete: true },
      { eventId: 'evt-2', ts: '2026-12-04T09:00:03Z', role: 'assistant', content: '完整回答' },
    ]

    const host = mount()
    await flush()

    const rows = assistantRows(host)
    expect(rows).toHaveLength(2)
    expect(rows[0].querySelector('.incomplete-badge')?.textContent).toBe('未完成')
    expect(rows[0].querySelector('.cursor')).toBeNull()
    expect(rows[1].querySelector('.incomplete-badge')).toBeNull()
  })

  it('顶部只保留图库入口：账本与设置改由底部页签/我的进入', async () => {
    const host = mount()
    await flush()
    const header = host.querySelector('.chat-header') as HTMLElement
    expect(header.querySelector('[data-testid="chat-gallery-entry"]')).toBeTruthy()
    expect(header.textContent).not.toContain('💰')
    expect(header.textContent).not.toContain('⚙')
    expect(header.querySelector('[aria-label="打开账本"]')).toBeNull()
    expect(header.querySelector('[aria-label="设置"]')).toBeNull()
  })
})
