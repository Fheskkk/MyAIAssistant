import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import KnowledgeLibraryAccessCard from '../src/views/settings/KnowledgeLibraryAccessCard.vue'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return { ...actual, apiRequest: vi.fn() }
})

const mockedRequest = vi.mocked(apiRequest)

/**
 * 授权卡对非 ready 状态的说明（后端 GET /knowledge/access 的 state）：
 * - pending：首次初始化还没有完成，后端在进程内自己重试，用户稍候即可；
 * - unavailable：授权记录损坏或形状不合法（后端不会重试，要用户手动修复
 *   state/library_access.json），或库目录暂时读不到（暂时性，稍后会恢复）。
 * 两种状态的提示必须说清各自的处理办法，不能共用一句「请稍后重试」。
 */

const LIBRARIES = [{ library_id: 'default', name: '默认知识库', ai_access: false }]

let mounted: ReturnType<typeof createApp> | null = null

async function mountCard(state: string): Promise<HTMLElement> {
  mockedRequest.mockResolvedValue({ state, revision: 0, libraries: LIBRARIES })
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(KnowledgeLibraryAccessCard)
  mounted.mount(host)
  await nextTick()
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
  await nextTick()
  return host
}

function unreadyText(host: HTMLElement): string | null {
  return host.querySelector('[data-testid="knowledge-access-unready"]')?.textContent?.trim() ?? null
}

function toggleDisabled(host: HTMLElement): boolean {
  return (host.querySelector('[data-testid="knowledge-access-toggle-default"]') as HTMLButtonElement).disabled
}

beforeEach(() => {
  mockedRequest.mockReset()
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
})

describe('知识库授权卡 · 非 ready 状态的说明', () => {
  it('pending：首次初始化还没有完成，后端会自动重试，请稍候；不让用户去处理文件', async () => {
    const host = await mountCard('pending')

    const text = unreadyText(host)
    expect(text).toContain('尚未初始化')
    expect(text).toContain('初始化还没有完成')
    expect(text).toContain('会自动重试')
    expect(text).not.toContain('library_access.json')
    expect(text).not.toContain('不会自动重试')
    expect(toggleDisabled(host)).toBe(true)
  })

  it('unavailable：记录损坏或格式不合法时后端不会自动重试，要手动修复 state/library_access.json；库目录暂时读不到则稍后恢复', async () => {
    const host = await mountCard('unavailable')

    const text = unreadyText(host)
    expect(text).toContain('暂不可读')
    expect(text).toContain('损坏')
    expect(text).toContain('格式不合法')
    expect(text).toContain('state/library_access.json')
    expect(text).toContain('不会自动重试')
    expect(text).toContain('库目录')
    expect(text).not.toContain('尚未初始化')
    expect(toggleDisabled(host)).toBe(true)
  })

  it('ready：没有说明条，开关可用', async () => {
    const host = await mountCard('ready')

    expect(unreadyText(host)).toBeNull()
    expect(toggleDisabled(host)).toBe(false)
  })
})
