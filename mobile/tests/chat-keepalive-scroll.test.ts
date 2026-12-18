// @vitest-environment jsdom

import { KeepAlive, createApp, defineComponent, h, nextTick, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * UI2（安卓）页签保活：KeepAlive 复用组件时滚动容器重新插入会把 scrollTop 归零。
 * 用真实 ChatView + 真实的 KeepAlive 缓存机制，只把滚动几何与 scrollTop 写入打桩，
 * 断言「激活时把离开前的位置写回去」。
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
  for (let i = 0; i < 10; i += 1) await Promise.resolve()
  await nextTick()
}

const SCROLL_HEIGHT = 10_000
const CLIENT_HEIGHT = 1_000

let scrollWrites: number[] = []
const scrollValues = new Map<Element, number>()

beforeEach(() => {
  document.body.innerHTML = ''
  scrollWrites = []
  scrollValues.clear()
  // 几何打桩：jsdom 没有布局，isAtBottom / scrollToBottom 需要真实量级
  Object.defineProperty(HTMLElement.prototype, 'scrollHeight', {
    configurable: true,
    get: () => SCROLL_HEIGHT,
  })
  Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
    configurable: true,
    get: () => CLIENT_HEIGHT,
  })
  Object.defineProperty(HTMLElement.prototype, 'scrollTop', {
    configurable: true,
    get(this: HTMLElement) {
      // 真实浏览器：节点脱离文档（KeepAlive 把子树搬进隐藏容器）时 scrollTop 读 0。
      // 上一版用例没模拟这一点，所以“失活兜底读 0 覆盖正确位置”的 bug 测不出来。
      if (!this.isConnected) return 0
      return scrollValues.get(this) ?? 0
    },
    set(this: HTMLElement, value: number) {
      scrollWrites.push(value)
      scrollValues.set(this, value)
    },
  })
  Object.assign(chat, {
    currentSid: 's1',
    status: 'open',
    timeline: Array.from({ length: 30 }, (_, index) => ({
      eventId: `evt_${index}`,
      ts: `2026-12-01T09:${String(index).padStart(2, '0')}:00+08:00`,
      role: index % 2 === 0 ? 'user' : 'assistant',
      content: `第 ${index} 条`,
    })),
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

afterEach(() => {
  delete (HTMLElement.prototype as unknown as Record<string, unknown>).scrollHeight
  delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientHeight
  delete (HTMLElement.prototype as unknown as Record<string, unknown>).scrollTop
})

/** 页签容器替身：KeepAlive 里放一个 v-if 的 ChatView（切页签 = 缓存/激活） */
function mountTabs(): { host: HTMLElement; show: ReturnType<typeof ref<boolean>> } {
  const show = ref(true)
  const Tabs = defineComponent({
    setup() {
      return () => h(KeepAlive, null, {
        default: () => (show.value ? h(ChatView) : null),
      })
    },
  })
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(Tabs).mount(host)
  return { host, show }
}

describe('安卓页签切换：对话列表滚动位置', () => {
  it('对话→记账→形象→我的→对话：回到对话时停在离开前的位置', async () => {
    const { host, show } = mountTabs()
    await flush()

    const scroller = host.querySelector('.messages') as HTMLElement
    expect(scroller, '对话页应有滚动容器').not.toBeNull()

    // 用户上滚到中间：位置记录 + 跟随关闭
    scrollValues.set(scroller, 4200)
    scroller.dispatchEvent(new Event('scroll'))
    await flush()

    // 切走四个页签再回来（KeepAlive 缓存 → 失活/激活）
    scrollWrites = []
    show.value = false
    await flush()
    // 失活后容器已脱离文档：此刻 scrollTop 读出来就是 0（这是回归的触发条件）
    expect(scroller.isConnected, '失活时组件应被移出文档').toBe(false)
    expect(scroller.scrollTop, '脱离文档后 scrollTop 归零').toBe(0)
    show.value = true
    await flush()

    // 激活时把位置写回（不是 0，也不是滚到底）
    expect(scrollWrites, '激活时应恢复离开前的 scrollTop').toContain(4200)
    expect(scrollWrites).not.toContain(SCROLL_HEIGHT)
    expect(scroller.scrollTop).toBe(4200)
  })

  it('跳转看旧消息后切页签：回到跳转位置，不拉到底，且「回到最新」还在', async () => {
    const { host, show } = mountTabs()
    await flush()

    // 模拟搜索跳转后的窗：jumpedAway + hasNewer 为真，位置在锚点页中段
    chat.jumpedAway = true
    chat.hasNewer = true
    const scroller = host.querySelector('.messages') as HTMLElement
    scrollValues.set(scroller, 2600)
    scroller.dispatchEvent(new Event('scroll'))
    await flush()

    scrollWrites = []
    show.value = false
    await flush()
    show.value = true
    await flush()

    expect(scrollWrites, '跳转位置要保住').toContain(2600)
    expect(scrollWrites, '跳转态不应被拉到底').not.toContain(SCROLL_HEIGHT)
    expect(scroller.scrollTop).toBe(2600)
    // 「回到最新」入口仍在（hasNewer / jumpedAway 驱动）
    expect(host.querySelector('[data-testid="chat-return-latest"]')).not.toBeNull()
  })

  it('跟随态（贴底）激活：直接回到底部，不留在旧位置', async () => {
    const { host, show } = mountTabs()
    await flush()

    const scroller = host.querySelector('.messages') as HTMLElement
    // 贴底：scrollTop = scrollHeight - clientHeight → isAtBottom 为真
    scrollValues.set(scroller, SCROLL_HEIGHT - CLIENT_HEIGHT)
    scroller.dispatchEvent(new Event('scroll'))
    await flush()

    scrollWrites = []
    show.value = false
    await flush()
    show.value = true
    await flush()

    expect(scrollWrites, '跟随态应滚到底（scrollTop = scrollHeight）').toContain(SCROLL_HEIGHT)
  })
})
