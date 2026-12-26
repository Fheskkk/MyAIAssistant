import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { settings } from '../src/stores/settings'
import { useCallSession } from '../src/call/session'
import type { AudioCapture } from '../src/call/capture'

class FakeSocket {
  readyState = 0
  sent: string[] = []
  closed: number[] = []
  private listeners = new Map<string, Set<(event?: unknown) => void>>()

  constructor(public url: string) {}

  addEventListener(type: string, listener: (event?: unknown) => void): void {
    const set = this.listeners.get(type) ?? new Set()
    set.add(listener)
    this.listeners.set(type, set)
  }

  removeEventListener(type: string, listener: (event?: unknown) => void): void {
    this.listeners.get(type)?.delete(listener)
  }

  emit(type: string, event?: unknown): void {
    for (const listener of [...(this.listeners.get(type) ?? [])]) listener(event)
  }

  open(): void {
    this.readyState = 1
    this.emit('open')
  }

  send(data: string | ArrayBuffer): void {
    if (typeof data === 'string') this.sent.push(data)
  }

  close(code = 1000): void {
    this.readyState = 3
    this.closed.push(code)
    this.emit('close', { code })
  }

  closeFromServer(code: number, reason = ''): void {
    this.readyState = 3
    this.emit('close', { code, reason })
  }

  messageFromServer(payload: unknown): void {
    this.emit('message', { data: JSON.stringify(payload) })
  }
}

class FakeCapture implements AudioCapture {
  sampleRate = { value: 16000 }
  started = false
  stopped = false

  constructor(private readonly onFrame: (pcm: Int16Array) => void) {}

  async start(): Promise<void> {
    this.started = true
  }

  async stop(): Promise<void> {
    this.stopped = true
  }

  emit(pcm: Int16Array): void {
    this.onFrame(pcm)
  }
}

let sockets: FakeSocket[] = []
let captures: FakeCapture[] = []

beforeEach(() => {
  sockets = []
  captures = []
  settings.serverBase = 'http://server.test:8800'
  settings.apiToken = 'secret'
  vi.stubGlobal('WebSocket', Object.assign(function (url: string) {
    const socket = new FakeSocket(url)
    sockets.push(socket)
    return socket
  }, { OPEN: 1 }))
})

afterEach(() => {
  vi.unstubAllGlobals()
})

function makeSession(callbacks: { onFinal?: () => void; onIgnored?: () => void; onFailure?: () => void } = {}) {
  return useCallSession({
    ...callbacks,
    wsFactory: (url) => {
      const socket = new FakeSocket(url)
      sockets.push(socket)
      return socket as unknown as WebSocket
    },
    captureFactory: ({ onFrame }) => {
      const capture = new FakeCapture(onFrame)
      captures.push(capture)
      return capture
    },
  })
}

async function start(session: ReturnType<typeof makeSession>): Promise<FakeSocket> {
  const starting = session.start()
  await Promise.resolve()
  sockets[0].open()
  expect(await starting).toBe(true)
  return sockets[0]
}

describe('实时 ASR 上行会话', () => {
  it('URL 使用 ws 与 token，挂断发送 cancel 且不触发 final', async () => {
    const onFinal = vi.fn()
    const session = makeSession({ onFinal })
    const socket = await start(session)

    expect(socket.url).toBe('ws://server.test:8800/stream/audio?token=secret')
    captures[0].emit(new Int16Array(1600).fill(1000))
    await session.stop('cancel')

    expect(socket.sent).toContain(JSON.stringify({ type: 'cancel' }))
    expect(onFinal).not.toHaveBeenCalled()
    expect(captures[0].stopped).toBe(true)
  })

  it('手动停止发送 end.reason=manual，音频足够时触发一次 final', async () => {
    const onFinal = vi.fn()
    const session = makeSession({ onFinal })
    const socket = await start(session)
    captures[0].emit(new Int16Array(1600).fill(1000))

    await session.stop('manual')

    expect(socket.sent).toContain(JSON.stringify({ type: 'end', reason: 'manual' }))
    expect(onFinal).toHaveBeenCalledTimes(1)
  })

  it('不足 100ms 的录音走 onIgnored，不进入思考态', async () => {
    const onFinal = vi.fn()
    const onIgnored = vi.fn()
    const session = makeSession({ onFinal, onIgnored })
    await start(session)

    await session.stop('vad')

    expect(onFinal).not.toHaveBeenCalled()
    expect(onIgnored).toHaveBeenCalledTimes(1)
  })

  it('上一轮采集尚未释放时，下一轮 start 等待且不会关闭新连接', async () => {
    const session = makeSession()
    const firstSocket = await start(session)
    captures[0].emit(new Int16Array(1600).fill(1000))
    let releaseCapture: (() => void) | null = null
    captures[0].stop = () => new Promise<void>((resolve) => {
      releaseCapture = resolve
    })

    const stopping = session.stop('vad')
    const restarting = session.start()
    await Promise.resolve()
    expect(sockets).toHaveLength(1)

    releaseCapture?.()
    await stopping
    await vi.waitFor(() => expect(sockets).toHaveLength(2))
    sockets[1].open()
    expect(await restarting).toBe(true)
    expect(firstSocket.closed).toEqual([1000])
    expect(sockets[1].closed).toEqual([])
  })

  it('等待上一轮释放期间收到取消，迟到的 start 不再开麦', async () => {
    const session = makeSession()
    await start(session)
    captures[0].emit(new Int16Array(1600).fill(1000))
    let releaseCapture: (() => void) | null = null
    captures[0].stop = () => new Promise<void>((resolve) => {
      releaseCapture = resolve
    })
    const stopping = session.stop('vad')
    const restarting = session.start()

    session.stop('cancel')
    releaseCapture?.()
    await stopping

    expect(await restarting).toBe(false)
    expect(sockets).toHaveLength(1)
    expect(captures).toHaveLength(1)
  })

  it('stop 后立即 dispose 不使正在释放的 cancel 失效', async () => {
    const session = makeSession()
    const socket = await start(session)
    captures[0].emit(new Int16Array(1600).fill(1000))
    let releaseCapture: (() => void) | null = null
    captures[0].stop = () => new Promise<void>((resolve) => {
      releaseCapture = resolve
    })

    const stopping = session.stop('cancel')
    session.dispose()
    releaseCapture?.()
    await stopping

    expect(socket.sent).toContain(JSON.stringify({ type: 'cancel' }))
  })

  it('1013 关闭通知 ASR 未装配失败，不当作正常 final', async () => {
    const onFinal = vi.fn()
    const onFailure = vi.fn()
    const session = makeSession({ onFinal, onFailure })
    const socket = await start(session)
    captures[0].emit(new Int16Array(1600).fill(1000))

    socket.close(1013)

    expect(onFailure).toHaveBeenCalledWith(expect.stringContaining('ASR'))
    expect(onFinal).not.toHaveBeenCalled()
  })
})

describe('discard 模式上行收尾与失败原因（useCallSession）', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  function trackSocket(url: string): WebSocket {
    const socket = new FakeSocket(url)
    sockets.push(socket)
    return socket as unknown as WebSocket
  }

  async function waitSocketAfter(count: number): Promise<FakeSocket> {
    await vi.waitFor(() => expect(sockets.length).toBeGreaterThan(count))
    return sockets[sockets.length - 1]
  }

  async function startDiscard() {
    const onFinal = vi.fn()
    const onIgnored = vi.fn()
    const onFailure = vi.fn()
    const onNotice = vi.fn()
    const session = useCallSession({
      vad: 'off',
      discardOnAsrFailure: true,
      onFinal,
      onIgnored,
      onFailure,
      onNotice,
      wsFactory: trackSocket,
      captureFactory: ({ onFrame }) => {
        const capture = new FakeCapture(onFrame)
        captures.push(capture)
        return capture
      },
    })
    const before = sockets.length
    const pending = session.start()
    const socket = await waitSocketAfter(before)
    socket.open()
    await pending
    return { session, socket, onFinal, onIgnored, onFailure, onNotice }
  }

  it('开启 discard 后 URL 带参数，停止收音进入 transcribing 等服务端：密钥失败只报原因不进 final', async () => {
    const { session, socket, onFinal, onNotice } = await startDiscard()
    expect(new URL(socket.url).searchParams.get('on_asr_failure')).toBe('discard')
    for (let i = 0; i < 5; i += 1) captures[0].emit(new Int16Array(1600).fill(1000))

    await session.stop('manual')
    expect(session.state.value).toBe('transcribing')
    expect(socket.closed, '客户端不能先关连接导致收不到服务端原因').toEqual([])
    expect(onFinal).not.toHaveBeenCalled()

    socket.messageFromServer({ type: 'speech_notice', kind: 'asr', code: 'asr_auth_failed', message: '语音识别失败：API Key 无效' })
    socket.closeFromServer(1000, 'asr_auth_failed')
    await vi.waitFor(() => expect(onNotice).toHaveBeenCalledTimes(1))

    expect(onNotice).toHaveBeenCalledWith('语音识别失败：API Key 无效', false)
    expect(onFinal, '已丢弃的识别绝不可回调 onFinal').not.toHaveBeenCalled()
    expect(session.state.value).toBe('idle')
    session.dispose()
  })

  it('空结果 asr_empty 以 soft=true 通知并明确告知未听清，不触发 final', async () => {
    const { session, socket, onFinal, onNotice } = await startDiscard()
    for (let i = 0; i < 5; i += 1) captures[0].emit(new Int16Array(1600).fill(1000))
    await session.stop('manual')

    socket.messageFromServer({ type: 'speech_notice', kind: 'asr', code: 'asr_empty', message: '没有识别到说话声，请再说一次' })
    socket.closeFromServer(1000, 'asr_empty')
    await vi.waitFor(() => expect(onNotice).toHaveBeenCalledTimes(1))
    expect(onNotice).toHaveBeenCalledWith(expect.stringContaining('说话声'), true)
    expect(onFinal).not.toHaveBeenCalled()
    session.dispose()
  })

  it('discard 模式下识别成功（服务端正常 1000 关闭）仍触发一次 onFinal', async () => {
    const { session, socket, onFinal, onNotice } = await startDiscard()
    for (let i = 0; i < 5; i += 1) captures[0].emit(new Int16Array(1600).fill(1000))
    await session.stop('manual')
    socket.closeFromServer(1000, '')
    await vi.waitFor(() => expect(onFinal).toHaveBeenCalledTimes(1))
    expect(onNotice).not.toHaveBeenCalled()
    session.dispose()
  })

  it('开局未绑识别模型（1013/asr_not_configured）与密钥未设（asr_key_missing）提示具体且指引去电脑端', async () => {
    for (const [reason, expectedPart] of [
      ['asr_not_configured', '尚未配置语音识别模型'],
      ['asr_key_missing', 'API Key 未设置'],
      ['asset_store_missing', '存储未就绪'],
    ] as const) {
      const onNotice = vi.fn()
      const onFinal = vi.fn()
      const session = useCallSession({
        discardOnAsrFailure: true,
        onNotice,
        onFinal,
        wsFactory: trackSocket,
        captureFactory: ({ onFrame }) => new FakeCapture(onFrame),
      })
      const before = sockets.length
      const pending = session.start()
      const sock = await waitSocketAfter(before)
      sock.open()
      await Promise.resolve()
      sock.closeFromServer(1013, reason)
      const ok = await pending

      expect(ok, `${reason} 开局被拒应返回 false`).toBe(false)
      expect(onFinal).not.toHaveBeenCalled()
      expect(onNotice).toHaveBeenCalledTimes(1)
      const [message, soft] = onNotice.mock.calls[0]
      expect(soft).toBe(false)
      expect(message).toContain(expectedPart)
      if (reason !== 'asset_store_missing') expect(message).toContain('电脑端')
      session.dispose()
    }
  })

  it('另一处正在收音（1008/uplink_busy）提示先结束那边，不再只笼统说被拒绝', async () => {
    const onNotice = vi.fn()
    const session = useCallSession({
      discardOnAsrFailure: true,
      onNotice,
      wsFactory: trackSocket,
      captureFactory: ({ onFrame }) => new FakeCapture(onFrame),
    })
    const before = sockets.length
    const pending = session.start()
    const sock = await waitSocketAfter(before)
    sock.open()
    await Promise.resolve()
    sock.closeFromServer(1008, 'uplink_busy')
    await pending
    expect(onNotice.mock.calls[0]?.[0]).toContain('另一处')
    session.dispose()
  })

  it('握手未成功时经 HTTP 探活区分「令牌无效」与「连不上服务器」', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 401 })))
    const onAuth = vi.fn()
    const s1 = useCallSession({
      discardOnAsrFailure: true,
      onNotice: onAuth,
      wsFactory: trackSocket,
      captureFactory: ({ onFrame }) => new FakeCapture(onFrame),
    })
    const p1 = s1.start()
    await vi.waitFor(() => expect(sockets.length).toBeGreaterThan(0))
    sockets[0].emit('close', { code: 1006 })
    await p1
    expect(onAuth.mock.calls[0]?.[0]).toContain('访问令牌')
    s1.dispose()

    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline') }))
    const onNet = vi.fn()
    const s2 = useCallSession({
      discardOnAsrFailure: true,
      onNotice: onNet,
      wsFactory: trackSocket,
      captureFactory: ({ onFrame }) => new FakeCapture(onFrame),
    })
    const p2 = s2.start()
    await vi.waitFor(() => expect(sockets.length).toBeGreaterThanOrEqual(2))
    sockets[1].emit('close', { code: 1006 })
    await p2
    expect(onNet.mock.calls[0]?.[0]).toContain('连不上服务器')
    s2.dispose()
  })

  it('麦克风被其他应用占用（NotReadableError）时报占用原因而不是泛泛连接失败', async () => {
    const onNotice = vi.fn()
    const session = useCallSession({
      discardOnAsrFailure: true,
      onNotice,
      wsFactory: trackSocket,
      captureFactory: () => ({
        sampleRate: { value: 16000 },
        start: async () => {
          const err = new Error('busy') as Error & { name: string }
          err.name = 'NotReadableError'
          throw err
        },
        stop: async () => {},
      } as unknown as AudioCapture),
    })
    const before = sockets.length
    const pending = session.start()
    const sock = await waitSocketAfter(before)
    sock.open()
    await pending
    expect(onNotice.mock.calls[0]?.[0]).toContain('占用')
    session.dispose()
  })
})
