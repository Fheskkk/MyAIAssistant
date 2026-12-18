import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * UI2 消息查找浮层（桌面）：
 * - 空查询提示 / 加载 / 失败可重试 / 无结果四态；
 * - 结果带角色、时间、关键词高亮与前后文；
 * - 点结果 → 关浮层 + 带 anchor 参数跳回对话页（ChatView 据此定位）；
 * - 侧栏「查找消息」入口与总消息数（不列会话、不按日期分组）。
 */

const mocks = vi.hoisted(() => ({
  apiRequest: vi.fn(),
  push: vi.fn(),
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return { ...actual, apiRequest: mocks.apiRequest }
})

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: {} }),
  useRouter: () => ({ push: mocks.push, replace: vi.fn() }),
  // 侧栏用 RouterLink 包设置齿轮：给个渲染 slot 的替身
  RouterLink: {
    name: 'RouterLink',
    setup(_props: unknown, { slots }: { slots: Record<string, (() => unknown) | undefined> }) {
      return () => slots.default?.()
    },
  },
}))

import MessageSearchPanel from '../src/components/MessageSearchPanel.vue'
import AppSidebar from '../src/components/AppSidebar.vue'
import { closeMessageSearch, openMessageSearch, searchOpen, setTimelineTotal } from '../src/stores/messageSearch'

let mounted: ReturnType<typeof createApp> | null = null

function mount(component: unknown): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(component as never)
  mounted.component('router-link', { render() { return null } })
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  await nextTick()
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
  await nextTick()
}

async function type(_host: HTMLElement, text: string): Promise<void> {
  const input = document.querySelector('[data-testid="message-search-input"]') as HTMLInputElement
  input.value = text
  input.dispatchEvent(new Event('input'))
  await flush()
}

async function search(host: HTMLElement, text: string): Promise<void> {
  await type(host, text)
  const input = document.querySelector('[data-testid="message-search-input"]') as HTMLInputElement
  input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
  await flush()
}

beforeEach(() => {
  mocks.apiRequest.mockReset()
  mocks.push.mockReset()
  closeMessageSearch()
  setTimelineTotal(0)
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  closeMessageSearch()
  vi.restoreAllMocks()
})

describe('消息查找浮层', () => {
  it('未打开时不渲染；打开后空查询给提示', async () => {
    const host = mount(MessageSearchPanel)
    await flush()
    expect(document.body.querySelector('.search-panel')).toBeNull()

    openMessageSearch()
    await flush()
    expect(document.body.querySelector('.search-panel')).not.toBeNull()
    expect(document.body.textContent).toContain('输入关键词')
    expect(mocks.apiRequest).not.toHaveBeenCalled()
  })

  it('命中结果带角色、时间、关键词高亮与前后文，并显示总数', async () => {
    mocks.apiRequest.mockResolvedValue({
      total: 3,
      items: [{
        event_id: 'evt_1',
        ts: '2026-12-18T09:05:00+08:00',
        session_id: 'ses_1',
        role: 'user',
        excerpt: '今天北京天气不错',
        before: [{ event_id: 'evt_0', role: 'assistant', content: '昨天聊到出行' }],
        after: [{ event_id: 'evt_2', role: 'assistant', content: '那明天呢' }],
      }],
    })
    const host = mount(MessageSearchPanel)
    openMessageSearch()
    await flush()

    await search(host, '天气')

    const called = mocks.apiRequest.mock.calls[0]
    expect(String(called[1])).toContain('history/search')
    expect(decodeURIComponent(String(called[1]))).toContain('q=天气')

    expect(document.body.textContent).toContain('共 3 条结果')
    expect(document.body.textContent).toContain('09:05')
    expect(document.body.textContent).toContain('昨天聊到出行')
    expect(document.body.textContent).toContain('那明天呢')
    const marks = [...document.querySelectorAll('.hit-mark')].map((node) => node.textContent)
    expect(marks).toEqual(['天气'])
  })

  it('无结果与失败两态各自可辨，失败可重试', async () => {
    const host = mount(MessageSearchPanel)
    openMessageSearch()
    await flush()

    mocks.apiRequest.mockResolvedValueOnce({ total: 0, items: [] })
    await search(host, '不存在的词')
    expect(document.querySelector('[data-testid="message-search-empty"]')?.textContent).toContain('没有找到')

    mocks.apiRequest.mockRejectedValueOnce(new Error('网络不可用'))
    await search(host, '再搜一次')
    expect(document.body.textContent).toContain('搜索失败：网络不可用')

    mocks.apiRequest.mockResolvedValueOnce({ total: 1, items: [{
      event_id: 'evt_9', ts: '2026-12-18T10:00:00+08:00', role: 'assistant',
      excerpt: '再搜一次就有了', before: [], after: [],
    }] })
    const retry = [...document.querySelectorAll('button')].find((b) => b.textContent?.trim() === '重试')
    retry?.dispatchEvent(new Event('click'))
    await flush()
    expect(document.body.textContent).toContain('共 1 条结果')
  })

  it('点结果：关浮层并带着锚点跳回对话页', async () => {
    mocks.apiRequest.mockResolvedValue({
      total: 1,
      items: [{
        event_id: 'evt_42', ts: '2026-12-18T10:00:00+08:00', role: 'user',
        excerpt: '目标', before: [], after: [],
      }],
    })
    const host = mount(MessageSearchPanel)
    openMessageSearch()
    await flush()
    await search(host, '目标')

    const hit = document.querySelector('.search-hit') as HTMLButtonElement
    hit.dispatchEvent(new Event('click'))
    await flush()

    expect(mocks.push).toHaveBeenCalledWith({ path: '/', query: { anchor: 'evt_42' } })
    expect(searchOpen.value).toBe(false)
  })
})

describe('侧栏：总消息数与查找入口', () => {
  it('有总数时显示条数，入口可打开查找浮层，且没有会话列表', async () => {
    setTimelineTotal(128)
    const host = mount(AppSidebar)
    await flush()

    expect(host.querySelector('[data-testid="sidebar-total"]')?.textContent).toContain('共 128 条消息')
    const entry = host.querySelector('[data-testid="sidebar-search"]') as HTMLButtonElement
    expect(entry).not.toBeNull()
    entry.dispatchEvent(new Event('click'))
    await flush()
    expect(searchOpen.value).toBe(true)
    // 侧栏只有导航与统计，不出现「今天 / 昨天」这种按日期分组的会话列表
    expect(host.textContent).not.toContain('今天')
    expect(host.textContent).not.toContain('昨天')
  })
})
