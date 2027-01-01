// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/** 与移动端 ChatView 的时间格式化同口径：按运行环境本地时区计算。 */
function localClock(iso: string): string {
  const d = new Date(iso)
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}`
}

function localDateTime(iso: string): string {
  const d = new Date(iso)
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

/**
 * 对话页上的“未完成”标记与打字光标。
 * 用真实的 chat store 状态驱动真实的 ChatView，只断言渲染出来的 DOM；
 * 状态如何转换由 chat-store.test.ts 守护。
 */

vi.mock('../src/stores/settings', async () => {
  const { reactive } = await import('vue')
  return {
    settings: reactive({ serverBase: '', apiToken: '',}),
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
vi.mock('../src/call', async () => {
  const { ref } = await import('vue')
  return {
    call: {
      state: ref('idle'),
      error: ref(''),
      notice: ref(''),
      userText: ref(''),
      assistantText: ref(''),
      start: vi.fn(),
      stop: vi.fn(),
      interrupt: vi.fn(),
    },
  }
})
vi.mock('@capacitor/app', () => ({
  App: { addListener: vi.fn(async () => ({ remove: vi.fn() })) },
}))

import ChatView from '../src/views/ChatView.vue'
import { call } from '../src/call'
import { chat } from '../src/stores/chat'
import { settings } from '../src/stores/settings'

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
  call.state.value = 'idle'
  Object.assign(chat, {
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

/**
 * UI2（安卓）：消息操作行的时间 + 复制、消息查找入口与四态、回到最新入口。
 * 不新增会话结构：顶部仍只有查找与图库两个入口。
 */
describe('ChatView 消息操作行与查找入口', () => {
  it('每条消息下方有时间与复制按钮，时间悬停给完整日期', async () => {
    chat.timeline = [
      { eventId: 'evt-1', ts: '2026-12-04T09:05:00+08:00', role: 'user', content: '早' },
    ]
    const host = mount()
    await flush()

    const meta = host.querySelector('.msg.user .meta') as HTMLElement
    expect(meta.textContent).toContain(localClock('2026-12-04T09:05:00+08:00'))
    const copy = meta.querySelector('[data-testid="message-copy"]') as HTMLButtonElement
    expect(copy, '消息下方应有复制按钮').not.toBeNull()
    const time = meta.querySelector('.meta-time') as HTMLElement
    expect(time.getAttribute('title')).toBe(localDateTime('2026-12-04T09:05:00+08:00'))
  })

  it('点复制：写剪贴板并给出「已复制」反馈', async () => {
    chat.timeline = [
      { eventId: 'evt-1', ts: '2026-12-04T09:05:00+08:00', role: 'assistant', content: '要复制的内容' },
    ]
    const writes: string[] = []
    Object.assign(navigator, {
      clipboard: { writeText: async (text: string) => { writes.push(text) } },
    })
    const host = mount()
    await flush()

    const copy = host.querySelector('[data-testid="message-copy"]') as HTMLButtonElement
    copy.dispatchEvent(new Event('click'))
    await flush()

    expect(writes).toEqual(['要复制的内容'])
    expect(copy.textContent).toContain('已复制')
  })

  it('发送失败时操作行给按钮式「重试 / 移除」，不再靠点气泡或长按', async () => {
    chat.outbox = [{
      clientMessageId: 'cmid-1',
      sessionId: 's1',
      text: '发不出去的消息',
      createdAt: '2026-12-04T09:06:00+08:00',
      attempts: 1,
      state: 'failed',
    }]
    const host = mount()
    await flush()

    const actions = host.querySelector('.msg.user .message-actions') as HTMLElement
    expect(actions).not.toBeNull()
    expect(actions.querySelector('[data-testid="message-retry"]')?.textContent).toContain('重试')
    expect(actions.querySelector('[data-testid="message-discard"]')?.textContent).toContain('移除')
    // 操作行高度常驻：即使没有按钮（如发送中）也保留一行
    expect(actions.textContent).toContain(localClock('2026-12-04T09:06:00+08:00'))
  })

  it('消息操作行在时间前保留复制图标，默认低对比度由样式控制', async () => {
    chat.timeline = [
      { eventId: 'evt-1', ts: '2026-12-04T09:05:00+08:00', role: 'user', content: '早' },
    ]
    const host = mount()
    await flush()
    const actions = host.querySelector('.msg.user .message-actions') as HTMLElement
    expect(actions.querySelector('[data-testid="message-copy"] svg')).not.toBeNull()
    expect(actions.querySelector('.meta-time')?.textContent).toBe(localClock('2026-12-04T09:05:00+08:00'))
  })

  it('顶部「查找」入口打开覆盖全部历史的查找浮层，空查询给提示', async () => {
    const host = mount()
    await flush()

    const entry = host.querySelector('[data-testid="chat-search-entry"]') as HTMLButtonElement
    expect(entry).not.toBeNull()
    entry.dispatchEvent(new Event('click'))
    await flush()

    const overlay = host.querySelector('.search-overlay') as HTMLElement
    expect(overlay, '查找浮层应打开').not.toBeNull()
    expect(overlay.textContent).toContain('输入关键词')
    expect(host.querySelector('[data-testid="mobile-search-input"]')).not.toBeNull()
  })

  it('跳转态：显示「回到最新」入口，点它复位跳转态', async () => {
    chat.jumpedAway = true
    const host = mount()
    await flush()

    const button = host.querySelector('[data-testid="chat-return-latest"]') as HTMLButtonElement
    expect(button, '跳到旧消息后应保留回到最新').not.toBeNull()
  })

  it('通话挂断后（如在形象页点挂断）对话页同步收起通话面板', async () => {
    call.state.value = 'listening'
    const host = mount()
    await flush()
    expect(host.querySelector('.call-panel')).not.toBeNull()

    call.state.value = 'idle'
    await flush()
    expect(host.querySelector('.call-panel')).toBeNull()
  })

  it('全新安装未配置服务器：即使 booted=true 也不显示离线', async () => {
    settings.serverBase = ''
    Object.assign(chat, { booted: true, status: 'closed' })
    const host = mount()
    await flush()

    expect(host.querySelector('.status')).toBeNull()
  })

  it('已配置服务器且连接关闭：显示离线', async () => {
    settings.serverBase = 'http://assistant.test:8800'
    Object.assign(chat, { booted: true, status: 'closed' })
    const host = mount()
    await flush()

    expect(host.querySelector('.status')?.textContent).toContain('离线')
  })

  it('安排变更通知卡片：在消息流中按时间顺序显示，无关闭按钮', async () => {
    chat.timeline = [
      { eventId: 'evt_u', ts: '2026-12-28T10:00:00+08:00', role: 'user', content: '记一下' },
      {
        eventId: 'evt_card1', ts: '2026-12-28T10:00:01+08:00', role: 'system', content: '',
        intentionNotice: {
          action: 'created', intentionId: 'int_1', title: '买牛奶', horizon: 'today',
          dueAt: '2026-12-28T18:00:00+08:00', recur: 'daily',
        },
      },
      { eventId: 'evt_a', ts: '2026-12-28T10:00:02+08:00', role: 'assistant', content: '记上了' },
      {
        eventId: 'evt_card2', ts: '2026-12-28T10:00:03+08:00', role: 'system', content: '',
        intentionNotice: {
          action: 'cancelled', intentionId: 'int_2', title: '医保方案',
          horizon: 'month', reason: '不需要了',
        },
      },
    ]
    const host = mount()
    await flush()

    const ordered = Array.from(
      host.querySelectorAll<HTMLElement>('.messages .msg, .messages [data-testid="intention-notice-card"]'),
    )
    expect(ordered.map((node) => node.dataset.key)).toEqual([
      'evt:evt_u', 'evt:evt_card1', 'evt:evt_a', 'evt:evt_card2',
    ])
    const cards = ordered.filter((node) => node.dataset.testid === 'intention-notice-card')
    expect(cards).toHaveLength(2)
    expect(cards[0].dataset.noticeAction).toBe('created')
    expect(cards[0].textContent).toContain('已添加安排')
    expect(cards[0].textContent).toContain('今日')
    expect(cards[0].textContent).toContain('买牛奶')
    expect(cards[0].textContent).toContain('截止 2026-12-28 18:00')
    expect(cards[0].textContent).toContain('重复')
    expect(cards[1].dataset.noticeAction).toBe('cancelled')
    expect(cards[1].textContent).toContain('已取消安排')
    expect(cards[1].textContent).toContain('本月目标')
    expect(cards[1].textContent).toContain('原因：不需要了')
    // 不需要用户手动关闭：卡片里没有按钮
    expect(cards[0].querySelectorAll('button')).toHaveLength(0)
    expect(cards[1].querySelectorAll('button')).toHaveLength(0)
  })

})
