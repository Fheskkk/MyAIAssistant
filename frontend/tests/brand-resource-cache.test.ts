import { beforeEach, describe, expect, it, vi } from 'vitest'

const epoch = { value: 0 }
const profile = {
  id: 'profile-1', base_url: 'https://backend-a.test', server_id: 'server-a',
}
vi.mock('../src/stores/connectionEpoch', () => ({
  currentConnectionEpoch: () => epoch.value,
}))
vi.mock('../src/stores/connection', () => ({
  ensureConnectionProfiles: vi.fn(async () => {}),
}))
vi.mock('../src/api/base', () => ({
  readActiveProfile: () => profile,
  normalizeBase: (value: string) => value.replace(/\/$/, ''),
}))
vi.mock('../src/api/client', () => ({
  currentApiBase: () => profile.base_url,
  joinUrl: (base: string, path: string) => `${base}/${path}`,
  authHeaders: () => undefined,
}))

import { avatars, brand, loadBrand } from '../src/stores/brand'
import { resetResourceCacheForTests } from '../src/companion/resourceCache'

function manifest(serverId: string, avatarName: string) {
  const sha = serverId === 'server-b' ? 'b'.repeat(64) : 'a'.repeat(64)
  return {
    server_id: serverId,
    resources: [
      { path: 'brand.json', size: 20, sha256: sha, kind: 'brand' },
      { path: `${avatarName}-头像.png`, size: 10, sha256: sha, kind: 'avatar' },
    ],
  }
}

describe('brand resource cache', () => {
  beforeEach(() => {
    resetResourceCacheForTests()
    localStorage.clear()
    epoch.value = 0
    profile.base_url = 'https://backend-a.test'
    profile.server_id = 'server-a'
    brand.value = { ai_name: 'zero', user_name: '用户', app_title: 'zero' }
    avatars.value = { ai: null, user: null }
    const invoke = vi.fn(async (command: string, args: Record<string, unknown>) => ({
      path: args.path,
      sha256: args.sha256,
      size: args.size ?? 10,
      local_path: `/cache/${args.profileId}/${args.path}`,
      cached: true,
    }))
    ;(window as unknown as { __TAURI__: unknown }).__TAURI__ = {
      core: {
        invoke,
        convertFileSrc: (path: string) => `asset://${path}`,
      },
    }
    global.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/identity')) {
        return new Response(JSON.stringify({ server_id: profile.server_id }), { status: 200 })
      }
      if (url.includes('resources/manifest')) {
        return new Response(JSON.stringify(manifest(profile.server_id, '日和')), { status: 200 })
      }
      if (url.endsWith('/brand.json')) {
        return new Response(
          JSON.stringify({ ai_name: '日和', user_name: '测试用户', app_title: '日和' }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        )
      }
      return new Response('not found', { status: 404 })
    }) as unknown as typeof fetch
  })

  it('uses current backend local brand and avatar URLs', async () => {
    await loadBrand()
    expect(brand.value.ai_name).toBe('日和')
    expect(avatars.value.ai).toBe('asset:///cache/profile-1/日和-头像.png')
    expect(localStorage.getItem('assistant.resourceManifest.profile-1')).toContain('server-a')
    expect(avatars.value.user).toBeNull()
    // identity + manifest + local brand + absent user avatar network probe.
    // The cached AI avatar itself must not trigger a network request.
    const urls = vi.mocked(global.fetch).mock.calls.map(([input]) => String(input))
    expect(urls.filter((url) => url.includes('日和-头像.png'))).toHaveLength(0)
    expect(urls.some((url) => url.endsWith('brand.json'))).toBe(true)
  })

  it('falls back to network brand fetch when manifest is unsupported', async () => {
    global.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/identity')) {
        return new Response(JSON.stringify({ server_id: 'server-a' }), { status: 200 })
      }
      if (url.includes('resources/manifest')) return new Response('missing', { status: 404 })
      if (url.endsWith('/brand.json')) {
        return new Response(
          JSON.stringify({ ai_name: '网络名称' }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        )
      }
      return new Response('missing', { status: 404 })
    }) as unknown as typeof fetch

    await loadBrand()
    expect(brand.value.ai_name).toBe('网络名称')
  })

  it('ignores SPA HTML fallback for brand and avatar resources', async () => {
    delete (window as unknown as { __TAURI__?: unknown }).__TAURI__
    const html = '<!doctype html><title>app</title>'
    global.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/identity')) {
        return new Response(
          JSON.stringify({ server_id: 'server-a' }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        )
      }
      if (url.includes('resources/manifest')) return new Response('missing', { status: 404 })
      if (url.endsWith('/brand.json') || url.endsWith('-头像.png')) {
        return new Response(html, {
          status: 200,
          headers: { 'content-type': 'text/html; charset=utf-8' },
        })
      }
      return new Response('missing', { status: 404 })
    }) as unknown as typeof fetch

    await loadBrand()
    expect(brand.value).toEqual({ ai_name: 'zero', user_name: '用户', app_title: 'zero' })
    expect(avatars.value).toEqual({ ai: null, user: null })
  })

  // ── names_revision/names_state 的唯一来源是 GET /config/brand（brand.json 不带）：
  //    它失败（未认证、网络）绝不能影响品牌主链路与匿名的 brand.json 路径 ──

  const JSON_HEADERS = { 'content-type': 'application/json' }

  /** 走网络回退的后端：brand.json 公开可读，/config/brand 的应答由各用例决定。 */
  function installNetworkBackend(
    serverId: string,
    configBrand: () => Response | Promise<Response>,
  ): void {
    global.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.endsWith('/identity')) {
        return new Response(JSON.stringify({ server_id: serverId }), { status: 200 })
      }
      if (url.includes('resources/manifest')) return new Response('missing', { status: 404 })
      if (url.endsWith('/brand.json')) {
        return new Response(
          JSON.stringify({
            ai_name: '小助手', user_name: '测试用户', app_title: '小助手', ai_avatar_version: 'v1',
          }),
          { status: 200, headers: JSON_HEADERS },
        )
      }
      if (url.endsWith('/config/brand')) return configBrand()
      if (url.includes('-头像.png')) {
        return new Response(new Uint8Array([137, 80, 78, 71]), {
          status: 200, headers: { 'content-type': 'image/png' },
        })
      }
      return new Response('missing', { status: 404 })
    }) as unknown as typeof fetch
  }

  /** 让不被 loadBrand 等待的 names 请求（fire-and-forget）也落定。 */
  async function settleBackground(): Promise<void> {
    for (let index = 0; index < 3; index += 1) await new Promise<void>((resolve) => setTimeout(resolve, 0))
  }

  it('切换后端后，迟到的 /config/brand 响应不得把旧后端的 names_revision 写进新后端的品牌', async () => {
    let releaseA: () => void = () => {}
    installNetworkBackend('server-a', () => new Promise<Response>((resolve) => {
      releaseA = () => resolve(new Response(
        JSON.stringify({ names_revision: 99, names_state: 'ok' }),
        { status: 200, headers: JSON_HEADERS },
      ))
    }))
    await loadBrand() // 后端 A：names 请求挂起

    epoch.value += 1
    profile.base_url = 'https://backend-b.test'
    profile.server_id = 'server-b'
    installNetworkBackend('server-b', () => new Response(
      JSON.stringify({ names_revision: 2, names_state: 'ok' }),
      { status: 200, headers: JSON_HEADERS },
    ))
    await loadBrand()
    await settleBackground()
    expect(brand.value.names_revision).toBe(2)

    releaseA() // A 的响应此时才到
    await settleBackground()

    expect(brand.value.names_revision).toBe(2)
  })

})
