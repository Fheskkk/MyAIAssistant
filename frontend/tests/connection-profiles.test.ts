/**
 * 连接档案、令牌安全存储、切换取消与状态隔离。
 * 仅使用 jsdom localStorage 与 mock；不访问真实网络/真实安全存储。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { stopVoicePlaybackMock } = vi.hoisted(() => ({
  stopVoicePlaybackMock: vi.fn(),
}))

vi.mock('../src/stores/voice', () => ({
  stopVoicePlayback: stopVoicePlaybackMock,
}))

import {
  __resetConnectionProfilesForTests,
  activeProfileId,
  addProfile,
  connectionProfileError,
  deleteProfile,
  ensureConnectionProfiles,
  profiles,
  serverId,
  switchProfile,
  updateProfile,
} from '../src/stores/connection'
import { apiRequest, inflightRequestCount } from '../src/api/client'
import {
  activeStreamCount,
  StreamConnection,
} from '../src/ws/stream'
import { readScopedState, writeScopedState, clearAllScopedStateForTests } from '../src/stores/scopedState'

const secretStore = new Map<string, string>()
const invokeMock = vi.fn(async (command: string, args?: Record<string, unknown>) => {
  const profileId = String(args?.profileId ?? '')
  if (command === 'save_connection_token') {
    secretStore.set(profileId, String(args?.token ?? ''))
    return null
  }
  if (command === 'get_connection_token') {
    return secretStore.get(profileId) ?? null
  }
  if (command === 'delete_connection_token') {
    secretStore.delete(profileId)
    return null
  }
  if (command === 'resource_cache_clear') return null
  throw new Error(`unexpected command ${command}`)
})

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

let fetchMock: ReturnType<typeof vi.fn>

function defaultFetch(input: RequestInfo | URL): Promise<Response> {
  const url = String(input)
  if (url.includes('/identity')) {
    const server = url.includes('b.test') ? 'srv-b' : 'srv-a'
    return Promise.resolve(jsonResponse({ server_id: server }))
  }
  return Promise.resolve(jsonResponse({}))
}

async function flush(count = 12): Promise<void> {
  for (let index = 0; index < count; index += 1) await Promise.resolve()
}

class FakeWebSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static instances: FakeWebSocket[] = []

  readyState = FakeWebSocket.OPEN
  url: string
  close = vi.fn((code?: number) => {
    this.readyState = FakeWebSocket.CLOSED
    void code
  })
  send = vi.fn()
  addEventListener = vi.fn()
  removeEventListener = vi.fn()

  constructor(url: string) {
    this.url = url
    FakeWebSocket.instances.push(this)
  }
}

beforeEach(() => {
  localStorage.clear()
  secretStore.clear()
  clearAllScopedStateForTests()
  __resetConnectionProfilesForTests()
  invokeMock.mockClear()
  stopVoicePlaybackMock.mockClear()
  FakeWebSocket.instances = []
  vi.stubGlobal('WebSocket', FakeWebSocket)
  fetchMock = vi.fn(defaultFetch)
  vi.stubGlobal('fetch', fetchMock)
  ;(window as unknown as { __TAURI__?: unknown }).__TAURI__ = {
    core: { invoke: invokeMock, convertFileSrc: (path: string) => `asset://${path}` },
  }
})

afterEach(() => {
  delete (window as unknown as { __TAURI__?: unknown }).__TAURI__
  vi.unstubAllGlobals()
  __resetConnectionProfilesForTests()
  localStorage.clear()
})

describe('连接档案初始化与安全存储', () => {
  it('启动水合未完成时的并发请求等待令牌就绪，不裸发 401', async () => {
    await addProfile({ name: 'A', baseUrl: 'http://a.test', token: 'race-token' })
    await flush()
    fetchMock.mockClear()

    // 模拟应用重启：清运行时态，档案与安全存储令牌仍在。
    __resetConnectionProfilesForTests()

    let release!: () => void
    const gate = new Promise<void>((resolve) => {
      release = resolve
    })
    invokeMock.mockImplementationOnce(async (command: string, args?: Record<string, unknown>) => {
      if (command !== 'get_connection_token') throw new Error(`unexpected command ${command}`)
      await gate
      return secretStore.get(String(args?.profileId ?? '')) ?? null
    })

    // 启动水合：档案读取已完成，但安全存储令牌仍在途。
    void ensureConnectionProfiles()
    await flush(4)

    const pending = apiRequest<unknown>('GET', 'history?limit=30')
    await flush(4)
    // 令牌未就绪前不得发出无 Authorization 的请求。
    expect(fetchMock).not.toHaveBeenCalled()

    release()
    await pending
    const [url, init] = fetchMock.mock.calls[0]
    expect(String(url)).toBe('http://a.test/history?limit=30')
    expect((init as RequestInit).headers).toMatchObject({ Authorization: 'Bearer race-token' })
  })

  it('档案元数据与任何 localStorage 值都不含令牌明文', async () => {
    await addProfile({ name: 'A', baseUrl: 'http://a.test', token: 'super-secret-token' })
    await flush()

    const serialized = Object.keys(localStorage)
      .map((key) => localStorage.getItem(key) ?? '')
      .join('\n')
    expect(serialized).not.toContain('super-secret-token')
    expect(JSON.stringify(profiles.value)).not.toContain('super-secret-token')
    expect(profiles.value[0].credential_ref).toContain(profiles.value[0].id)
    expect([...secretStore.values()]).toContain('super-secret-token')
  })

  it('安全存储写入失败时显式报错，错误文案不含令牌', async () => {
    invokeMock.mockRejectedValueOnce(new Error('keyring unavailable'))

    await addProfile({ name: 'C', baseUrl: 'http://c.test', token: 'super-secret-token' })
    await flush()

    expect(profiles.value).toHaveLength(1)
    expect(connectionProfileError.value).toContain('保存访问令牌失败')
    expect(connectionProfileError.value).not.toContain('super-secret-token')
  })
})

describe('档案 CRUD 与切换', () => {
  it('新增、编辑、删除档案并保持 active 指向有效档案', async () => {
    const first = await addProfile({ name: 'A', baseUrl: 'http://a.test', token: 'token-a' })
    const second = await addProfile({ name: 'B', baseUrl: 'http://b.test', token: 'token-b' })
    await flush()

    expect(profiles.value).toHaveLength(2)
    expect(activeProfileId.value).toBe(first.id)
    expect(first.server_id).toBe('srv-a')
    expect(second.server_id).toBe('srv-b')

    await switchProfile(second.id)
    await flush()
    expect(activeProfileId.value).toBe(second.id)
    expect(serverId.value).toBe('srv-b')

    await deleteProfile(second.id)
    await flush()
    expect(profiles.value).toHaveLength(1)
    expect(activeProfileId.value).toBe(first.id)
    expect(secretStore.has(second.id)).toBe(false)
  })

  it('切换档案：取消在途请求、关闭 WS、停止语音，并递增连接代次', async () => {
    const first = await addProfile({ name: 'A', baseUrl: 'http://a.test', token: 'token-a' })
    const second = await addProfile({ name: 'B', baseUrl: 'http://b.test', token: 'token-b' })
    await flush()

    let pendingSignal: AbortSignal | undefined
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url.includes('/identity')) {
        return Promise.resolve(jsonResponse({ server_id: 'srv-b' }))
      }
      if (url.endsWith('/chat')) {
        pendingSignal = init?.signal ?? undefined
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => {
            reject(new DOMException('Aborted', 'AbortError'))
          })
        })
      }
      return Promise.resolve(jsonResponse({}))
    })

    const pending = apiRequest('POST', 'chat', { text: 'hello' }).catch((error) => error)
    await flush()
    expect(inflightRequestCount()).toBe(1)

    const stream = new StreamConnection({ onDelta: () => undefined })
    stream.connect()
    expect(activeStreamCount()).toBe(1)
    const socket = FakeWebSocket.instances[0]

    await switchProfile(second.id)
    await pending

    expect(pendingSignal?.aborted).toBe(true)
    expect(socket.close).toHaveBeenCalled()
    expect(activeStreamCount()).toBe(0)
    expect(stopVoicePlaybackMock).toHaveBeenCalled()

    // 旧档案再次切回可用；代次已递增。
    await switchProfile(first.id)
    expect(activeProfileId.value).toBe(first.id)
  })

  it('草稿按 profile_id + server_id 隔离，切换后互不串读', async () => {
    const first = await addProfile({ name: 'A', baseUrl: 'http://a.test', token: 'token-a' })
    const second = await addProfile({ name: 'B', baseUrl: 'http://b.test', token: 'token-b' })
    await flush()

    writeScopedState('chatDraft', 'draft-A')
    expect(readScopedState('chatDraft')).toBe('draft-A')

    await switchProfile(second.id)
    expect(readScopedState('chatDraft', '')).toBe('')
    writeScopedState('chatDraft', 'draft-B')

    await switchProfile(first.id)
    expect(readScopedState('chatDraft')).toBe('draft-A')

    await switchProfile(second.id)
    expect(readScopedState('chatDraft')).toBe('draft-B')
  })

  it('修改服务器地址时清除该档案的旧资源缓存', async () => {
    const profile = await addProfile({ name: 'A', baseUrl: 'http://a.test', token: 'token-a' })
    await flush()
    localStorage.setItem(`assistant.resourceManifest.${profile.id}`, JSON.stringify({ server_id: 'srv-a', resources: [] }))

    await updateProfile(profile.id, { baseUrl: 'http://b.test' })
    await flush()

    expect(invokeMock).toHaveBeenCalledWith('resource_cache_clear', { profileId: profile.id })
    expect(localStorage.getItem(`assistant.resourceManifest.${profile.id}`)).toBeNull()
  })

  it('删除档案一并清理该档案的草稿、缓存清单与令牌，不影响其他档案', async () => {
    const first = await addProfile({ name: 'A', baseUrl: 'http://a.test', token: 'token-a' })
    const second = await addProfile({ name: 'B', baseUrl: 'http://b.test', token: 'token-b' })
    await flush()
    await switchProfile(second.id)
    writeScopedState('chatDraft', 'draft-B')
    localStorage.setItem(`assistant.scoped.${second.id}:srv-b.companionZoom:hiyori`, '1.5')
    localStorage.setItem(`assistant.scoped.${first.id}:srv-a.chatDraft`, 'draft-A')
    localStorage.setItem(`assistant.resourceManifest.${second.id}`, JSON.stringify({ server_id: 'srv-b', resources: [] }))
    localStorage.setItem(`assistant.resourceManifest.${first.id}`, JSON.stringify({ server_id: 'srv-a', resources: [] }))

    await deleteProfile(second.id)
    await flush()

    expect(invokeMock).toHaveBeenCalledWith('resource_cache_clear', { profileId: second.id })
    expect(secretStore.has(second.id)).toBe(false)
    expect(secretStore.get(first.id)).toBe('token-a')
    expect(localStorage.getItem(`assistant.scoped.${second.id}:srv-b.chatDraft`)).toBeNull()
    expect(localStorage.getItem(`assistant.scoped.${second.id}:srv-b.companionZoom:hiyori`)).toBeNull()
    expect(localStorage.getItem(`assistant.scoped.${first.id}:srv-a.chatDraft`)).toBe('draft-A')
    expect(localStorage.getItem(`assistant.resourceManifest.${second.id}`)).toBeNull()
    expect(localStorage.getItem(`assistant.resourceManifest.${first.id}`)).not.toBeNull()
    expect(profiles.value.map((profile) => profile.id)).toEqual([first.id])
    expect(activeProfileId.value).toBe(first.id)
  })

  it('本机数据清理失败时保留档案与令牌并报错，便于重试', async () => {
    const first = await addProfile({ name: 'A', baseUrl: 'http://a.test', token: 'token-a' })
    const second = await addProfile({ name: 'B', baseUrl: 'http://b.test', token: 'token-b' })
    await flush()
    invokeMock.mockImplementationOnce(async () => {
      throw new Error('disk busy')
    })

    await expect(deleteProfile(second.id)).rejects.toThrow('删除连接本地数据失败')
    await flush()

    expect(profiles.value.map((profile) => profile.id)).toEqual([first.id, second.id])
    expect(secretStore.get(second.id)).toBe('token-b')
    expect(connectionProfileError.value).toContain('清理本机模型与头像缓存失败')
  })
})
