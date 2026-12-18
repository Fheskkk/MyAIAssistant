import { beforeEach, describe, expect, it, vi } from 'vitest'

import { settings } from '../src/stores/settings'

const fetchMock = vi.fn()

vi.stubGlobal('fetch', fetchMock)

function response(body: unknown, status = 200): Response {
  return new Response(body === null ? null : JSON.stringify(body), {
    status,
    headers: body === null ? undefined : { 'Content-Type': 'application/json' },
  })
}

function imageResponse(status = 200): Response {
  return new Response(new Uint8Array([137, 80, 78, 71]), {
    status,
    headers: { 'Content-Type': 'image/png' },
  })
}

function requestUrl(input: RequestInfo | URL): string {
  return decodeURIComponent(String(input))
}

describe('移动端品牌头像', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    settings.serverBase = 'http://assistant.test:8800'
    settings.apiToken = 'secret-token'
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      value: vi.fn(() => `blob:avatar-${Math.random()}`),
    })
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      value: vi.fn(),
    })
  })

  it('携带令牌读取品牌，并按后端签发的头像地址加载 AI 与用户头像', async () => {
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = requestUrl(input)
      if (url.endsWith('/brand.json')) {
        return response({
          ai_name: '日和',
          user_name: '主人',
          app_title: '测试助手',
          ai_avatar_url: '/日和-头像.png?v=1',
          user_avatar_url: '/主人-头像.png?v=1',
        })
      }
      if (url.endsWith('/日和-头像.png?v=1') || url.endsWith('/主人-头像.png?v=1')) {
        return imageResponse()
      }
      return response(null, 404)
    })
    const { avatars, brand, loadBrand } = await import('../src/stores/brand')

    await loadBrand()

    expect(brand).toMatchObject({ ai_name: '日和', user_name: '主人', app_title: '测试助手' })
    expect(avatars.ai).toMatch(/^blob:avatar-/)
    expect(avatars.user).toMatch(/^blob:avatar-/)
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(init.headers).toMatchObject({ Authorization: 'Bearer secret-token' })
    const urls = fetchMock.mock.calls.map(([input]) => requestUrl(input))
    expect(urls).toContain('http://assistant.test:8800/日和-头像.png?v=1')
    expect(urls).toContain('http://assistant.test:8800/主人-头像.png?v=1')
  })

  it('品牌或头像缺席时回退内置 AI 头像，不伪造用户头像', async () => {
    fetchMock.mockResolvedValue(response(null, 404))
    const { avatars, brand, loadBrand } = await import('../src/stores/brand')

    await loadBrand()

    expect(brand.ai_name).toBe('zero')
    expect(brand.user_name).toBe('用户')
    expect(avatars.ai).toBeTruthy()
    expect(avatars.ai).not.toMatch(/^blob:/)
    expect(avatars.user).toBe('')
  })

  it('拒绝第三方绝对头像地址，避免把 Authorization 发送到外域', async () => {
    fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
      const url = requestUrl(input)
      if (url.endsWith('/companion/config')) {
        return response({ avatar_url: 'https://evil.test/avatar.png' })
      }
      if (url.endsWith('/brand.json')) return response({ ai_name: 'zero' })
      return imageResponse()
    })
    const { loadBrand } = await import('../src/stores/brand')

    await loadBrand()

    const urls = fetchMock.mock.calls.map(([input]) => requestUrl(input))
    expect(urls.some((url) => url.startsWith('https://evil.test'))).toBe(false)
  })

  it('网络不可达时静默回退，不产生未处理的异步异常', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'))
    const { avatars, loadBrand } = await import('../src/stores/brand')

    await expect(loadBrand()).resolves.toBeUndefined()
    expect(avatars.ai).toBeTruthy()
    expect(avatars.user).toBe('')
  })

  it('连接切换后，上一服务器的迟到响应不能覆盖新头像', async () => {
    let resolveOldBrand: ((value: Response) => void) | undefined
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = requestUrl(input)
      if (url.includes('old.test') && url.endsWith('/brand.json')) {
        return new Promise<Response>((resolve) => {
          resolveOldBrand = resolve
        })
      }
      if (url.includes('new.test') && url.endsWith('/brand.json')) {
        return Promise.resolve(response({
          ai_name: '新助手', user_name: '新用户', ai_avatar_url: '/新助手-头像.png?v=1',
        }))
      }
      if (url.endsWith('/新助手-头像.png?v=1')) return Promise.resolve(imageResponse())
      return Promise.resolve(response(null, 404))
    })
    const { avatars, loadBrand } = await import('../src/stores/brand')

    settings.serverBase = 'http://old.test:8800'
    const oldLoad = loadBrand()
    settings.serverBase = 'http://new.test:8800'
    await loadBrand()
    resolveOldBrand?.(response({
      ai_name: '旧助手', user_name: '旧用户', ai_avatar_url: '/旧助手-头像.png?v=1',
    }))
    await oldLoad

    expect(avatars.ai).toMatch(/^blob:avatar-/)
    const urls = fetchMock.mock.calls.map(([input]) => requestUrl(input))
    expect(urls.some((url) => url.endsWith('/旧助手-头像.png?v=1'))).toBe(false)
  })
})
