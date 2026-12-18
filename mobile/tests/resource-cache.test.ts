import { beforeEach, describe, expect, it, vi } from 'vitest'

const state = vi.hoisted(() => ({
  files: new Map<string, string>(),
  prefs: new Map<string, string>(),
  native: true,
}))

vi.mock('@capacitor/core', () => ({
  Capacitor: {
    isNativePlatform: () => state.native,
  },
}))

vi.mock('@capacitor/filesystem', () => ({
  Directory: { Data: 'DATA' },
  Filesystem: {
    readFile: vi.fn(async ({ path }: { path: string }) => {
      const data = state.files.get(path)
      if (data === undefined) throw new Error('not_found')
      return { data }
    }),
    writeFile: vi.fn(async ({ path, data }: { path: string; data: string }) => {
      state.files.set(path, data)
      return { uri: path }
    }),
  },
}))

vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: vi.fn(async ({ key }: { key: string }) => ({ value: state.prefs.get(key) ?? null })),
    set: vi.fn(async ({ key, value }: { key: string; value: string }) => {
      state.prefs.set(key, value)
    }),
  },
}))

const fetchMock = vi.fn()
vi.stubGlobal('fetch', fetchMock)

const encoder = new TextEncoder()

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function bytesResponse(bytes: Uint8Array, contentType: string): Response {
  return new Response(bytes, { status: 200, headers: { 'Content-Type': contentType } })
}

function base64FromBytes(bytes: Uint8Array): string {
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

async function sha256Hex(bytes: Uint8Array): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('')
}

interface ResourceSpec {
  path: string
  bytes: Uint8Array
  contentType?: string
}

async function manifestFor(serverId: string, resources: ResourceSpec[]) {
  return {
    server_id: serverId,
    resources: await Promise.all(resources.map(async ({ path, bytes, contentType }) => ({
      path,
      url: encodeURI(path),
      size: bytes.byteLength,
      sha256: await sha256Hex(bytes),
      content_type: contentType ?? (path.endsWith('.json') ? 'application/json' : 'image/png'),
    }))),
  }
}

function decodeUrl(input: RequestInfo | URL): string {
  return decodeURIComponent(String(input))
}

let objectUrlId = 0

beforeEach(() => {
  state.files.clear()
  state.prefs.clear()
  state.native = true
  fetchMock.mockReset()
  objectUrlId = 0
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    value: vi.fn(() => `blob:cached-${++objectUrlId}`),
  })
  Object.defineProperty(URL, 'revokeObjectURL', {
    configurable: true,
    value: vi.fn(),
  })
})

describe('安卓端品牌资源缓存', () => {
  it('首次加载按 server_id 分区写入，二次加载不再下载头像', async () => {
    const brandBytes = encoder.encode('{"ai_name":"日和"}')
    const avatarBytes = new Uint8Array([137, 80, 78, 71, 1])
    const manifest = await manifestFor('srv-a', [
      { path: 'brand.json', bytes: brandBytes },
      { path: '日和-头像.png', bytes: avatarBytes },
    ])
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = decodeUrl(input)
      if (url.endsWith('/companion/resources/manifest')) return jsonResponse(manifest)
      if (url.endsWith('/brand.json')) return bytesResponse(brandBytes, 'application/json')
      if (url.endsWith('/日和-头像.png')) return bytesResponse(avatarBytes, 'image/png')
      return jsonResponse(null, 404)
    })
    const { openBrandResourceCache } = await import('../src/resourceCache')

    const first = await openBrandResourceCache('http://assistant.test:8800', 'secret-token')
    expect(first).not.toBeNull()
    expect(await first?.readText('brand.json')).toContain('日和')
    expect(await first?.imageUrl('/日和-头像.png?v=1')).toMatch(/^blob:cached-/)
    expect(state.files.has('resources/srv-a/brand.json')).toBe(true)
    expect(state.files.has('resources/srv-a/日和-头像.png')).toBe(true)

    const avatarDownloads = () => fetchMock.mock.calls
      .filter(([input]) => decodeUrl(input).endsWith('/日和-头像.png')).length
    expect(avatarDownloads()).toBe(1)

    const second = await openBrandResourceCache('http://assistant.test:8800', 'secret-token')
    expect(await second?.readText('brand.json')).toContain('日和')
    expect(await second?.imageUrl('/日和-头像.png?v=1')).toMatch(/^blob:cached-/)
    expect(avatarDownloads()).toBe(1)
  })

  it('清单哈希变化后重新下载并覆盖本地文件', async () => {
    const oldBytes = new Uint8Array([137, 80, 78, 71, 1])
    const newBytes = new Uint8Array([137, 80, 78, 71, 2])
    let avatarBytes = oldBytes
    let manifest = await manifestFor('srv-a', [{ path: '日和-头像.png', bytes: oldBytes }])
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = decodeUrl(input)
      if (url.endsWith('/companion/resources/manifest')) return jsonResponse(manifest)
      if (url.endsWith('/日和-头像.png')) return bytesResponse(avatarBytes, 'image/png')
      return jsonResponse(null, 404)
    })
    const { openBrandResourceCache } = await import('../src/resourceCache')

    const first = await openBrandResourceCache('http://assistant.test:8800', 'token')
    await first?.imageUrl('日和-头像.png')
    expect(state.files.get('resources/srv-a/日和-头像.png')).toBe(base64FromBytes(oldBytes))

    avatarBytes = newBytes
    manifest = await manifestFor('srv-a', [{ path: '日和-头像.png', bytes: newBytes }])
    const second = await openBrandResourceCache('http://assistant.test:8800', 'token')
    await second?.imageUrl('日和-头像.png')
    expect(state.files.get('resources/srv-a/日和-头像.png')).toBe(base64FromBytes(newBytes))
  })

  it('不同后端使用各自 server_id 目录，互不覆盖', async () => {
    const baseA = 'http://a.test:8800'
    const baseB = 'http://b.test:8800'
    const bytesA = new Uint8Array([1, 1, 1])
    const bytesB = new Uint8Array([2, 2, 2])
    const manifestA = await manifestFor('srv-a', [{ path: 'zero-头像.png', bytes: bytesA }])
    const manifestB = await manifestFor('srv-b', [{ path: 'zero-头像.png', bytes: bytesB }])
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = decodeUrl(input)
      if (url.startsWith(baseA)) {
        if (url.endsWith('/companion/resources/manifest')) return jsonResponse(manifestA)
        return bytesResponse(bytesA, 'image/png')
      }
      if (url.startsWith(baseB)) {
        if (url.endsWith('/companion/resources/manifest')) return jsonResponse(manifestB)
        return bytesResponse(bytesB, 'image/png')
      }
      return jsonResponse(null, 404)
    })
    const { openBrandResourceCache } = await import('../src/resourceCache')

    const cacheA = await openBrandResourceCache(baseA, 'token')
    await cacheA?.imageUrl('zero-头像.png')
    const cacheB = await openBrandResourceCache(baseB, 'token')
    await cacheB?.imageUrl('zero-头像.png')

    expect(cacheA?.serverId).toBe('srv-a')
    expect(cacheB?.serverId).toBe('srv-b')
    expect(state.files.get('resources/srv-a/zero-头像.png')).toBe(base64FromBytes(bytesA))
    expect(state.files.get('resources/srv-b/zero-头像.png')).toBe(base64FromBytes(bytesB))
    const servers = JSON.parse(state.prefs.get('mobile.resourceServerByBase') ?? '{}')
    expect(servers).toMatchObject({ [baseA]: 'srv-a', [baseB]: 'srv-b' })
  })

  it('离线启动使用上次清单与本地文件，不再请求资源', async () => {
    const avatarBytes = new Uint8Array([9, 8, 7])
    const manifest = await manifestFor('srv-a', [{ path: 'zero-头像.png', bytes: avatarBytes }])
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = decodeUrl(input)
      if (url.endsWith('/companion/resources/manifest')) return jsonResponse(manifest)
      return bytesResponse(avatarBytes, 'image/png')
    })
    const { openBrandResourceCache } = await import('../src/resourceCache')
    const online = await openBrandResourceCache('http://assistant.test:8800', 'token')
    expect(await online?.imageUrl('zero-头像.png')).toMatch(/^blob:cached-/)

    fetchMock.mockRejectedValue(new TypeError('fetch failed'))
    const offline = await openBrandResourceCache('http://assistant.test:8800', 'token')
    expect(offline?.serverId).toBe('srv-a')
    expect(await offline?.imageUrl('zero-头像.png')).toMatch(/^blob:cached-/)
    expect(fetchMock.mock.calls.filter(([input]) => decodeUrl(input).endsWith('/zero-头像.png'))
      .length).toBe(1)
  })

  it('清单接口返回 503：从未缓存过就返回 null 让调用方走网络，缓存过则沿用上次的清单与本地文件', async () => {
    const avatarBytes = new Uint8Array([9, 8, 7])
    const manifest = await manifestFor('srv-a', [{ path: 'zero-头像.png', bytes: avatarBytes }])
    let manifestAvailable = false
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = decodeUrl(input)
      if (url.endsWith('/companion/resources/manifest')) {
        return manifestAvailable
          ? jsonResponse(manifest)
          : jsonResponse({ error: 'resource_manifest_unavailable' }, 503)
      }
      return bytesResponse(avatarBytes, 'image/png')
    })
    const { openBrandResourceCache } = await import('../src/resourceCache')

    expect(await openBrandResourceCache('http://assistant.test:8800', 'token')).toBeNull()

    manifestAvailable = true
    const online = await openBrandResourceCache('http://assistant.test:8800', 'token')
    expect(await online?.imageUrl('zero-头像.png')).toMatch(/^blob:cached-/)

    manifestAvailable = false
    const degraded = await openBrandResourceCache('http://assistant.test:8800', 'token')
    expect(degraded?.serverId).toBe('srv-a')
    expect(await degraded?.imageUrl('zero-头像.png')).toMatch(/^blob:cached-/)
    expect(fetchMock.mock.calls.filter(([input]) => decodeUrl(input).endsWith('/zero-头像.png'))
      .length).toBe(1)
  })

  it('非原生平台不启用文件缓存，清单内未收录的路径返回 null', async () => {
    const { openBrandResourceCache } = await import('../src/resourceCache')
    state.native = false
    expect(await openBrandResourceCache('http://assistant.test:8800', 'token')).toBeNull()
    expect(fetchMock).not.toHaveBeenCalled()

    state.native = true
    const manifest = await manifestFor('srv-a', [])
    fetchMock.mockImplementation(async () => jsonResponse(manifest))
    const cache = await openBrandResourceCache('http://assistant.test:8800', 'token')
    expect(await cache?.readText('missing.json')).toBeNull()
    expect(await cache?.imageUrl('missing.png')).toBeNull()
  })
})

describe('品牌加载接入资源缓存', () => {
  it('应用再次前台恢复时不重复下载头像', async () => {
    const avatarBytes = new Uint8Array([137, 80, 78, 71, 3])
    const brandJson = '{"ai_name":"日和","user_name":"主人","ai_avatar_url":"/日和-头像.png?v=1"}'
    const manifest = await manifestFor('srv-a', [
      { path: 'brand.json', bytes: encoder.encode(brandJson) },
      { path: '日和-头像.png', bytes: avatarBytes },
    ])
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = decodeUrl(input)
      if (url.endsWith('/companion/resources/manifest')) return jsonResponse(manifest)
      if (url.endsWith('/companion/config')) return jsonResponse(null, 404)
      if (url.endsWith('/brand.json')) return bytesResponse(encoder.encode(brandJson), 'application/json')
      if (url.endsWith('/日和-头像.png')) return bytesResponse(avatarBytes, 'image/png')
      return jsonResponse(null, 404)
    })
    const { settings } = await import('../src/stores/settings')
    settings.serverBase = 'http://assistant.test:8800'
    settings.apiToken = 'secret-token'
    const { avatars, loadBrand } = await import('../src/stores/brand')

    const avatarDownloads = () => fetchMock.mock.calls
      .filter(([input]) => decodeUrl(input).endsWith('/日和-头像.png')).length

    await loadBrand()
    expect(avatars.ai).toMatch(/^blob:cached-/)
    expect(avatarDownloads()).toBe(1)

    await loadBrand()
    expect(avatars.ai).toMatch(/^blob:cached-/)
    expect(avatarDownloads()).toBe(1)
  })
})
