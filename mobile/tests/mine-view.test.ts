// @vitest-environment jsdom

import { createApp, h, nextTick, reactive } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/stores/settings', async () => {
  const { reactive } = await import('vue')
  return { settings: reactive({ serverBase: 'http://192.168.1.9:8800' }) }
})
vi.mock('../src/stores/brand', async () => {
  const { reactive } = await import('vue')
  return {
    brand: reactive({ ai_name: '阿零' }),
    avatars: reactive({ ai: '' }),
  }
})

import MineView from '../src/views/MineView.vue'

function mount() {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const events = {
    settings: 0, about: 0, gallery: 0, memory: 0, knowledge: 0, notes: 0, intentions: 0,
  }
  const app = createApp({
    render: () => h(MineView as never, {
      onOpenSettings: () => { events.settings += 1 },
      onOpenAbout: () => { events.about += 1 },
      onOpenGallery: () => { events.gallery += 1 },
      onOpenMemory: () => { events.memory += 1 },
      onOpenKnowledge: () => { events.knowledge += 1 },
      onOpenNotes: () => { events.notes += 1 },
      onOpenIntentions: () => { events.intentions += 1 },
    }),
  })
  app.mount(host)
  return { host, events, unmount: () => app.unmount() }
}

beforeEach(() => {
  document.body.innerHTML = ''
})

describe('MineView', () => {
  it('shows the three blocks: content, settings and about', async () => {
    const { host, unmount } = mount()
    await nextTick()
    expect(host.querySelector('[data-testid="mine-notes"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="mine-intentions"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="mine-gallery"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="mine-memory"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="mine-knowledge"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="mine-settings"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="mine-about"]')).toBeTruthy()
    // 知识库可进入只读列表；建库与改说明仍指向电脑端
    expect(host.querySelector('[data-testid="mine-knowledge"]')?.textContent)
      .toContain('电脑端')
    expect(host.textContent).toContain('192.168.1.9:8800')
    unmount()
  })

  it('routes each entry to settings, about or gallery', async () => {
    const { host, events, unmount } = mount()
    await nextTick()
    ;(host.querySelector('[data-testid="mine-notes"]') as HTMLElement).click()
    ;(host.querySelector('[data-testid="mine-intentions"]') as HTMLElement).click()
    ;(host.querySelector('[data-testid="mine-settings"]') as HTMLElement).click()
    ;(host.querySelector('[data-testid="mine-about"]') as HTMLElement).click()
    ;(host.querySelector('[data-testid="mine-gallery"]') as HTMLElement).click()
    ;(host.querySelector('[data-testid="mine-memory"]') as HTMLElement).click()
    ;(host.querySelector('[data-testid="mine-knowledge"]') as HTMLElement).click()
    expect(events).toEqual({
      settings: 1, about: 1, gallery: 1, memory: 1, knowledge: 1, notes: 1, intentions: 1,
    })
    unmount()
  })

  it('安排入口在「内容」卡片里，标题为安排并标明只读', async () => {
    const { host, unmount } = mount()
    await nextTick()
    const row = host.querySelector('[data-testid="mine-intentions"]') as HTMLElement
    expect(row.tagName).toBe('BUTTON')
    expect(row.closest('.mine-card')).toBeTruthy()
    expect(row.textContent).toContain('安排')
    expect(row.textContent).toContain('只读')
    unmount()
  })

  it('笔记入口用助手名做标题，副标题写明只读', async () => {
    const { host, unmount } = mount()
    await nextTick()
    const row = host.querySelector('[data-testid="mine-notes"]') as HTMLElement
    expect(row.tagName).toBe('BUTTON')
    expect(row.textContent).toContain('阿零 的笔记')
    expect(row.textContent).toContain('只读')
    unmount()
  })

  it('opens a read-only knowledge page without management actions', async () => {
    const { host, unmount } = mount()
    await nextTick()
    const row = host.querySelector('[data-testid="mine-knowledge"]')
    expect(row?.tagName).toBe('BUTTON')
    expect(row?.textContent).toContain('AI 可读')
    expect(row?.textContent).toContain('建库、改说明在电脑端')
    unmount()
  })
})
