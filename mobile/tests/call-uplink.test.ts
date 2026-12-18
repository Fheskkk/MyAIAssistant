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
    sessionId: 's1',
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

    expect(socket.url).toBe('ws://server.test:8800/stream/s1/audio?token=secret')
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
