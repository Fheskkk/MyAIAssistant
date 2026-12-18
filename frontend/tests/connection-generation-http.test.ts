/**
 * 连接代次守卫（HTTP / WS / 音频）。
 * 只使用 mock fetch/WebSocket 与合成档案；不访问真实网络或安全存储。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  __resetConnectionProfilesForTests,
  activeProfileId,
  connectionEpoch,
  ensureConnectionProfiles,
  profiles,
  switchProfile,
  updateProfile,
} from '../src/stores/connection'
import {
  LS_ACTIVE_PROFILE,
  LS_CONNECTION_PROFILES,
  LS_CONNECTION_REVISION,
  credentialRefFor,
} from '../src/api/base'
import { apiRequest, setApiBase } from '../src/api/client'
import { StreamConnection, activeStreamCount } from '../src/ws/stream'
import { playVoiceAsset } from '../src/stores/voice'

function profile(id: string, base: string) {
  return {
    id,
    name: id,
    base_url: base,
    server_id: `srv-${id}`,
    last_used: '2026-11-24T00:00:00Z',
    credential_ref: credentialRefFor(id),
  }
}

function seedProfiles(active = 'prf_a'): void {
  localStorage.setItem(
    LS_CONNECTION_PROFILES,
    JSON.stringify([profile('prf_a', 'http://a.test'), profile('prf_b', 'http://b.test')]),
  )
  localStorage.setItem(LS_ACTIVE_PROFILE, active)
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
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
  close = vi.fn(() => {
    this.readyState = FakeWebSocket.CLOSED
  })
  send = vi.fn()
  private listeners = new Map<string, Array<(event: unknown) => void>>()

  constructor(url: string) {
    this.url = url
    FakeWebSocket.instances.push(this)
  }

  addEventListener(type: string, handler: (event: unknown) => void): void {
    const list = this.listeners.get(type) ?? []
    list.push(handler)
    this.listeners.set(type, list)
  }

  removeEventListener(): void {}

  emit(type: string, event: unknown): void {
    for (const handler of this.listeners.get(type) ?? []) handler(event)
  }
}

let fetchMock: ReturnType<typeof vi.fn>

beforeEach(async () => {
  localStorage.clear()
  __resetConnectionProfilesForTests()
  FakeWebSocket.instances = []
  vi.stubGlobal('WebSocket', FakeWebSocket)
  fetchMock = vi.fn((input: RequestInfo | URL) => {
    if (String(input).includes('/identity')) {
      return Promise.resolve(json({ server_id: 'srv-b' }))
    }
    return Promise.resolve(json({}))
  })
  vi.stubGlobal('fetch', fetchMock)
  seedProfiles()
  await ensureConnectionProfiles()
})

afterEach(() => {
  setApiBase(undefined)
  vi.unstubAllGlobals()
  __resetConnectionProfilesForTests()
  localStorage.clear()
})

describe('HTTP 连接代次', () => {
  it('切换后旧档案的迟到 HTTP 响应被拒绝，不交给调用方', async () => {
    let resolveLate: (response: Response) => void = () => undefined
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/identity')) return Promise.resolve(json({ server_id: 'srv-b' }))
      return new Promise<Response>((resolve) => {
        resolveLate = resolve
      })
    })

    const pending = apiRequest('GET', 'config/providers')
    await flush()
    connectionEpoch.value += 1
    resolveLate(json({ providers: [{ name: 'old-backend' }] }))

    await expect(pending).rejects.toThrow('连接已切换')
  })

  it('修改当前档案地址等同换后端：递增代次并关闭旧 WS', async () => {
    const stream = new StreamConnection('ses_1', { onDelta: () => undefined })
    stream.connect()
    expect(activeStreamCount()).toBe(1)
    const before = connectionEpoch.value

    await updateProfile('prf_a', { baseUrl: 'http://a2.test' })

    expect(connectionEpoch.value).toBeGreaterThan(before)
    expect(activeStreamCount()).toBe(0)
    expect(profiles.value[0].base_url).toBe('http://a2.test')
    expect(profiles.value[0].server_id).toBe('srv-b')
  })

  it('新档案请求使用新 base，API 调用未被代次守卫破坏', async () => {
    await switchProfile('prf_b')
    fetchMock.mockResolvedValueOnce(json({ providers: [] }))

    await apiRequest('GET', 'config/providers')

    expect(String(fetchMock.mock.calls.at(-1)?.[0])).toBe('http://b.test/config/providers')
    expect(activeProfileId.value).toBe('prf_b')
  })

  it('FormData 上传不附加 JSON Content-Type，body 原样传递', async () => {
    fetchMock.mockResolvedValueOnce(json({ ok: true }))
    const form = new FormData()
    form.append('file', new File(['png'], 'avatar.png', { type: 'image/png' }))

    await apiRequest('POST', 'config/brand/avatar/ai', form)

    const init = fetchMock.mock.calls.at(-1)?.[1] as RequestInit
    expect(String(fetchMock.mock.calls.at(-1)?.[0])).toBe(
      'http://a.test/config/brand/avatar/ai',
    )
    expect(new Headers(init.headers).get('Content-Type')).toBeNull()
    expect(init.body).toBe(form)
  })
})

describe('WS 连接代次', () => {
  it('其他窗口广播连接变更时取消本窗口 WS 并切到新档案', async () => {
    const stream = new StreamConnection('ses_1', { onDelta: () => undefined })
    stream.connect()
    expect(activeStreamCount()).toBe(1)

    // 模拟主窗切换后 overlay 窗口收到 storage 广播。
    localStorage.setItem(LS_ACTIVE_PROFILE, 'prf_b')
    const event = new Event('storage')
    Object.defineProperty(event, 'key', { value: LS_CONNECTION_REVISION })
    window.dispatchEvent(event)
    await flush(20)

    expect(activeStreamCount()).toBe(0)
    expect(activeProfileId.value).toBe('prf_b')
  })

  it('切换档案后旧 WS 的迟到消息被丢弃', async () => {
    const onDelta = vi.fn()
    const stream = new StreamConnection('ses_1', { onDelta })
    stream.connect()
    const socket = FakeWebSocket.instances[0]
    expect(socket).toBeTruthy()

    await switchProfile('prf_b')
    expect(activeStreamCount()).toBe(0)

    socket.emit('message', { data: '{"delta":"old-backend"}' })
    await flush()

    expect(onDelta).not.toHaveBeenCalled()
  })
})

describe('音频连接代次', () => {
  it('切换后旧档案的迟到音频拉流不再播放', async () => {
    setApiBase('http://a.test')
    const created: string[] = []
    class FakeAudio {
      src: string
      constructor(src: string) {
        this.src = src
        created.push(src)
      }
      addEventListener(): void {}
      removeEventListener(): void {}
      play(): Promise<void> {
        return Promise.resolve()
      }
      pause(): void {}
    }
    vi.stubGlobal('Audio', FakeAudio as unknown as typeof Audio)
    vi.stubGlobal('URL', {
      ...URL,
      createObjectURL: vi.fn(() => 'blob:old-audio'),
      revokeObjectURL: vi.fn(),
    })

    let resolveFetch: (response: Response) => void = () => undefined
    fetchMock.mockImplementation(() => new Promise<Response>((resolve) => {
      resolveFetch = resolve
    }))

    const pending = playVoiceAsset('ast_0123456789abcdef0123456789abcdef')
    await flush()
    connectionEpoch.value += 1
    resolveFetch(new Response(new Blob([new Uint8Array([1, 2])]), { status: 200 }))
    await pending
    await flush()

    expect(created).toHaveLength(0)
  })
})
