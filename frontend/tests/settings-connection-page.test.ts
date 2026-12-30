/**
 * 设置页连接档案管理（列表/新增/编辑/删除/切换/测试/server_id）。
 * 使用真实 store + mock Tauri invoke/fetch；不访问真实网络或安全存储。
 */
import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import SettingsConnectionPage from '../src/views/settings/SettingsConnectionPage.vue'
import {
  __resetConnectionProfilesForTests,
  activeProfileId,
  addProfile,
  ensureConnectionProfiles,
  profiles,
} from '../src/stores/connection'
import { clearAllScopedStateForTests } from '../src/stores/scopedState'
import { resetResourceCacheForTests } from '../src/companion/resourceCache'

const secretStore = new Map<string, string>()
const invokeMock = vi.fn(async (command: string, args?: Record<string, unknown>) => {
  const profileId = String(args?.profileId ?? '')
  if (command === 'save_connection_token') {
    secretStore.set(profileId, String(args?.token ?? ''))
    return null
  }
  if (command === 'get_connection_token') return secretStore.get(profileId) ?? null
  if (command === 'delete_connection_token') {
    secretStore.delete(profileId)
    return null
  }
  if (command === 'resource_cache_clear') return null
  throw new Error(`unexpected command ${command}`)
})

let fetchMock: ReturnType<typeof vi.fn>

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  })
}

async function flush(count = 16): Promise<void> {
  for (let index = 0; index < count; index += 1) await Promise.resolve()
}

function mountPage(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(SettingsConnectionPage).mount(host)
  return host
}

function setInput(element: Element | null, value: string): void {
  if (!(element instanceof HTMLInputElement)) throw new Error('input not found')
  element.value = value
  element.dispatchEvent(new Event('input'))
}

function profileItems(host: HTMLElement): HTMLElement[] {
  return Array.from(host.querySelectorAll<HTMLElement>('[data-testid="connection-profile-item"]'))
}

beforeEach(async () => {
  localStorage.clear()
  secretStore.clear()
  resetResourceCacheForTests()
  clearAllScopedStateForTests()
  __resetConnectionProfilesForTests()
  invokeMock.mockClear()
  fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input)
    if (url.includes('/identity')) return Promise.resolve(jsonResponse({ server_id: 'srv-shared' }))
    return Promise.resolve(jsonResponse({}))
  })
  vi.stubGlobal('fetch', fetchMock)
  ;(window as unknown as { __TAURI__?: unknown }).__TAURI__ = {
    core: { invoke: invokeMock, convertFileSrc: (path: string) => `asset://${path}` },
  }
  await ensureConnectionProfiles()
  await addProfile({ name: '客厅后端', baseUrl: 'http://a.test', token: 'token-a' })
  await addProfile({ name: '书房后端', baseUrl: 'http://b.test', token: 'token-b' })
  await flush()
})

afterEach(() => {
  resetResourceCacheForTests()
  delete (window as unknown as { __TAURI__?: unknown }).__TAURI__
  vi.unstubAllGlobals()
  __resetConnectionProfilesForTests()
  document.body.innerHTML = ''
  localStorage.clear()
})

describe('SettingsConnectionPage 连接档案', () => {
  it('展示档案列表、当前档案徽标与 server_id，且不回显令牌', async () => {
    const host = mountPage()
    await flush()

    expect(profileItems(host)).toHaveLength(2)
    const text = host.textContent ?? ''
    expect(text).toContain('客厅后端')
    expect(text).toContain('书房后端')
    expect(text).toContain('当前')
    expect(text).not.toContain('srv-shared')
    expect(text).not.toContain('token-a')
    expect(text).not.toContain('token-b')
    expect(localStorage.getItem('assistant.apiToken')).toBeNull()
  })

  it('新增档案：填名称/地址/令牌后保存并出现在列表', async () => {
    const host = mountPage()
    await flush()

    setInput(host.querySelector('[data-testid="connection-profile-name"]'), '公司后端')
    setInput(host.querySelector('[data-testid="connection-server-address"]'), 'https://c.test/')
    setInput(host.querySelector('[data-testid="connection-api-token"]'), 'token-c')
    host.querySelector<HTMLElement>('[data-testid="connection-save"]')?.click()
    await flush()

    expect(profiles.value).toHaveLength(3)
    const created = profiles.value.find((profile) => profile.name === '公司后端')
    expect(created?.base_url).toBe('https://c.test')
    expect(secretStore.get(created?.id ?? '')).toBe('token-c')
    expect(profileItems(host)).toHaveLength(3)
    expect(host.textContent).not.toContain('token-c')
  })

  it('切换档案：更新当前徽标并刷新身份', async () => {
    const host = mountPage()
    await flush()
    const target = profiles.value[1]

    const items = profileItems(host)
    items[1].querySelector<HTMLElement>('[data-testid="connection-profile-switch"]')?.click()
    await flush()

    expect(activeProfileId.value).toBe(target.id)
    const after = profileItems(host)
    expect(after[1].getAttribute('data-active')).toBe('true')
    expect(after[0].getAttribute('data-active')).toBe('false')
    expect(after[1].querySelector('[data-testid="connection-active-badge"]')).not.toBeNull()
  })

  it('编辑档案名称并保存', async () => {
    const host = mountPage()
    await flush()

    profileItems(host)[0].querySelector<HTMLElement>('[data-testid="connection-profile-edit"]')?.click()
    await flush()
    setInput(host.querySelector('[data-testid="connection-profile-name"]'), '客厅后端（新）')
    host.querySelector<HTMLElement>('[data-testid="connection-save"]')?.click()
    await flush()

    expect(profiles.value[0].name).toBe('客厅后端（新）')
    expect(host.textContent).toContain('客厅后端（新）')
  })

  it('测试连接：显示可达结果，不显示令牌', async () => {
    const host = mountPage()
    await flush()

    profileItems(host)[0].querySelector<HTMLElement>('[data-testid="connection-profile-test"]')?.click()
    await flush()

    const result = host.querySelector('[data-testid="connection-probe-result"]')
    expect(result?.textContent ?? '').toContain('已连接')
    expect(host.textContent).not.toContain('token-a')
  })

  it('代理档案在后端停机时提示后端不可达，而不是 HTTP 500 错误', async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/identity')) return Promise.resolve(jsonResponse({ server_id: 'srv-shared' }))
      if (url.endsWith('/config')) {
        // Vite 代理连不上后端时的真实响应：HTTP 500 + 空体（text/plain）
        return Promise.resolve(new Response('', {
          status: 500,
          headers: { 'Content-Type': 'text/plain' },
        }))
      }
      return Promise.resolve(jsonResponse({}))
    })
    const host = mountPage()
    await flush()

    profileItems(host)[0].querySelector<HTMLElement>('[data-testid="connection-profile-test"]')?.click()
    await flush()

    const text = host.querySelector('[data-testid="connection-probe-result"]')?.textContent ?? ''
    expect(text).toContain('连不上服务器')
    expect(text).not.toContain('后端返回错误')
  })

  it('显示当前后端缓存占用，并支持检查更新与二次确认清理', async () => {
    invokeMock.mockImplementation(async (command: string, args?: Record<string, unknown>) => {
      if (command === 'resource_cache_usage') return 5 * 1024 * 1024
      if (command === 'resource_cache_clear') return null
      if (command === 'resource_cache_stat') {
        return {
          path: args?.path, sha256: args?.sha256, size: 10,
          local_path: `/cache/${args?.profileId}/${args?.path}`, cached: true,
        }
      }
      if (command === 'get_connection_token') return secretStore.get(String(args?.profileId ?? '')) ?? null
      if (command === 'save_connection_token') {
        secretStore.set(String(args?.profileId ?? ''), String(args?.token ?? ''))
        return null
      }
      return null
    })
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/identity')) return Promise.resolve(jsonResponse({ server_id: 'srv-shared' }))
      if (url.includes('resources/manifest')) {
        return Promise.resolve(jsonResponse({
          server_id: 'srv-shared',
          resources: [{ path: 'brand.json', size: 10, sha256: 'a'.repeat(64), kind: 'brand' }],
        }))
      }
      return Promise.resolve(jsonResponse({}))
    })
    ;(window as unknown as { __TAURI__: unknown }).__TAURI__ = {
      core: { invoke: invokeMock, convertFileSrc: (path: string) => `asset://${path}` },
    }

    const host = mountPage()
    await flush()
    const panel = host.querySelector('[data-testid="resource-cache-panel"]')
    expect(panel).not.toBeNull()
    expect(host.querySelector('[data-testid="resource-cache-summary"]')?.textContent).toContain('5.0 MB')

    host.querySelector<HTMLElement>('[data-testid="resource-cache-resync"]')?.click()
    await flush()
    expect(invokeMock).toHaveBeenCalledWith('resource_cache_stat', expect.objectContaining({
      profileId: activeProfileId.value, path: 'brand.json',
    }))
    expect(host.querySelector('[data-testid="resource-cache-status"]')?.textContent).toContain('无需重复下载')

    const clear = host.querySelector<HTMLButtonElement>('[data-testid="resource-cache-clear"]')!
    await vi.waitFor(() => expect(clear.disabled).toBe(false))
    clear.click()
    await flush()
    expect(invokeMock).not.toHaveBeenCalledWith('resource_cache_clear', expect.anything())
    clear.click()
    await flush()
    expect(invokeMock).toHaveBeenCalledWith('resource_cache_clear', { profileId: activeProfileId.value })
  })

  it('删除当前档案需先二次确认，确认后清除本地数据并自动切到剩余档案', async () => {
    const host = mountPage()
    await flush()
    const active = activeProfileId.value
    localStorage.setItem(`assistant.scoped.${active}:srv-shared.chatDraft`, '旧草稿')

    profileItems(host)[0].querySelector<HTMLElement>('[data-testid="connection-profile-delete"]')?.click()
    await flush()

    // 仅弹出确认框，档案与令牌保持不变；确认框明确说明会清除本机该连接数据
    const dialog = host.querySelector('[data-testid="connection-delete-dialog"]')
    expect(dialog).not.toBeNull()
    expect(dialog?.textContent ?? '').toContain('模型/头像缓存')
    expect(host.querySelector('[data-testid="connection-delete-confirm"]')).not.toBeNull()
    expect(profiles.value.some((profile) => profile.id === active)).toBe(true)
    expect(invokeMock).not.toHaveBeenCalledWith('delete_connection_token', expect.anything())

    host.querySelector<HTMLElement>('[data-testid="connection-delete-confirm"]')?.click()
    await flush()

    expect(invokeMock).toHaveBeenCalledWith('resource_cache_clear', { profileId: active })
    expect(invokeMock).toHaveBeenCalledWith('delete_connection_token', { profileId: active })
    expect(localStorage.getItem(`assistant.scoped.${active}:srv-shared.chatDraft`)).toBeNull()
    expect(profiles.value.some((profile) => profile.id === active)).toBe(false)
    expect(profiles.value).toHaveLength(1)
    expect(activeProfileId.value).toBe(profiles.value[0].id)
    expect(profileItems(host)).toHaveLength(1)
    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="connection-delete-dialog"]')).toBeNull()
    })
  })

  it('取消删除时保留档案与安全存储令牌', async () => {
    const host = mountPage()
    await flush()
    const target = profiles.value[0]

    profileItems(host)[0].querySelector<HTMLElement>('[data-testid="connection-profile-delete"]')?.click()
    await flush()
    host.querySelector<HTMLElement>('[data-testid="connection-delete-cancel"]')?.click()
    await flush()

    expect(host.querySelector('[data-testid="connection-delete-dialog"]')).toBeNull()
    expect(profiles.value).toHaveLength(2)
    expect(profiles.value.some((profile) => profile.id === target.id)).toBe(true)
    expect(secretStore.get(target.id)).toBe('token-a')
  })
})
