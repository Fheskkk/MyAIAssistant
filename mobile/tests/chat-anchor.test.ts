// @vitest-environment jsdom

import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * UI2（安卓）：消息查找 → 锚点跳转 → 回到最新。
 * 只打桩网络面，走真实 chat store 状态机。
 */

const mocks = vi.hoisted(() => ({
  getHistoryAtAnchor: vi.fn(),
  getGlobalHistory: vi.fn(),
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return {
    ...actual,
    getHistoryAtAnchor: mocks.getHistoryAtAnchor,
    getGlobalHistory: mocks.getGlobalHistory,
  }
})

vi.mock('../src/stores/settings', async () => {
  const { reactive } = await import('vue')
  return {
    settings: reactive({ serverBase: 'http://assistant.test', apiToken: 't', githubToken: '', lastSessionId: '' }),
    updateSettings: vi.fn(async () => {}),
  }
})

vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: vi.fn(async () => ({ value: null })),
    set: vi.fn(async () => {}),
    remove: vi.fn(async () => {}),
  },
}))

import { backToLatest, chat, jumpToAnchor } from '../src/stores/chat'

function page(messages: Array<Record<string, unknown>>, extra: Record<string, unknown> = {}) {
  return { messages, has_more: false, next_before: null, oldest_ts: null, oldest_id: null, ...extra }
}

beforeEach(() => {
  mocks.getHistoryAtAnchor.mockReset()
  mocks.getGlobalHistory.mockReset()
  chat.timeline = []
  chat.timelineHasMore = false
  chat.jumpedAway = false
})

describe('消息查找的锚点跳转', () => {
  it('以锚点为页最新端替换时间线，并标记「跳转态」', async () => {
    mocks.getHistoryAtAnchor.mockResolvedValue(page([
      { event_id: 'evt_b', ts: '2026-01-01T10:00:00+08:00', role: 'user', content: '目标消息' },
    ], { has_more: true, next_before: '2026-01-01T10:00:00+08:00|evt_b' }))

    const ok = await jumpToAnchor('evt_b')

    expect(ok).toBe(true)
    expect(mocks.getHistoryAtAnchor).toHaveBeenCalledWith('evt_b', expect.any(Number))
    expect(chat.timeline.map((m) => m.content)).toEqual(['目标消息'])
    expect(chat.timelineHasMore).toBe(true)
    expect(chat.jumpedAway).toBe(true)
  })

  it('锚点不存在（服务端 404）：返回 false，原窗口不动', async () => {
    chat.timeline = [{ eventId: 'evt_x', ts: '2026-01-01T09:00:00+08:00', role: 'user', content: '原有内容' }]
    mocks.getHistoryAtAnchor.mockRejectedValue(new Error('anchor 不存在'))

    const ok = await jumpToAnchor('evt_gone')

    expect(ok).toBe(false)
    expect(chat.timeline.map((m) => m.content)).toEqual(['原有内容'])
    expect(chat.jumpedAway).toBe(false)
  })

  it('回到最新：重拉首页替换窗口并复位跳转态', async () => {
    chat.timeline = [{ eventId: 'evt_b', ts: '2026-01-01T10:00:00+08:00', role: 'user', content: '旧消息' }]
    chat.jumpedAway = true
    mocks.getGlobalHistory.mockResolvedValue(page([
      { event_id: 'evt_new', ts: '2026-01-02T10:00:00+08:00', role: 'assistant', content: '最新一条' },
    ]))

    await backToLatest()

    expect(chat.jumpedAway).toBe(false)
    expect(chat.timeline.map((m) => m.content)).toEqual(['最新一条'])
  })
})
