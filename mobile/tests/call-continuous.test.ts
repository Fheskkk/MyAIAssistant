/**
 * 安卓连续语音通话保活与纯沉默门控测试：
 * 保护「沉默不建立上行识别、超时/限流等软故障保持通话继续听、密钥等硬故障挂断并报原因、
 * 后台切出闭麦保活回前台续听、挂断/退出发 cancel 丢弃半句并取消重试」的用户行为。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createCallMachine, type CallDependencies, type CallSnapshot } from '../src/call/machine'
import { useCallSession } from '../src/call/session'
import { settings } from '../src/stores/settings'
import type { AudioCapture } from '../src/call/capture'
import type { StreamHandlers } from '../src/ws/stream'

class FakeSocket {
  readyState = 0
  binaryType = ''
  sentText: string[] = []
  sentBinary = 0
  closed: Array<{ code: number; reason: string }> = []
  private listeners = new Map<string, Set<(event?: unknown) => void>>()

  constructor(public url: string) {}

  addEventListener(type: string, listener: (event?: unknown) => void): void {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set())
    this.listeners.get(type)!.add(listener)
  }

  removeEventListener(type: string, listener: (event?: unknown) => void): void {
    this.listeners.get(type)?.delete(listener)
  }

  emit(type: string, event?: unknown): void {
    for (const fn of [...(this.listeners.get(type) ?? [])]) fn(event)
  }

  open(): void {
    this.readyState = 1
    this.emit('open')
  }

  send(data: string | ArrayBuffer): void {
    if (typeof data === 'string') this.sentText.push(data)
    else this.sentBinary += 1
  }

  close(code = 1000, reason = ''): void {
    this.readyState = 3
    this.closed.push({ code, reason })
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
  stopped = false
  constructor(private readonly onFrame: (pcm: Int16Array) => void) {}
  async start(): Promise<void> {}
  async stop(): Promise<void> { this.stopped = true }
  emit(pcm: Int16Array): void { this.onFrame(pcm) }
}

const LOUD = new Int16Array(1600).fill(12000)
const QUIET = new Int16Array(1600)

describe('安卓连续通话会话（continuous 门控）', () => {
  let sockets: FakeSocket[]
  let captures: FakeCapture[]

  beforeEach(() => {
    sockets = []
    captures = []
    settings.serverBase = 'http://server.test:8800'
    settings.apiToken = 'secret'
    vi.stubGlobal('WebSocket', Object.assign(class {}, { OPEN: 1 }))
    // session 内部通过 options.wsFactory 建连，global WebSocket 仅用于 OPEN 常量比较
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  function makeContinuousSession(extra: Partial<Parameters<typeof useCallSession>[0]> = {}) {
    return useCallSession({
      discardOnAsrFailure: true,
      continuous: true,
      vadParams: { thresholdDb: -40, silenceMs: 1000, minSpeechMs: 200 },
      wsFactory: (url) => {
        const s = new FakeSocket(url)
        sockets.push(s)
        return s as unknown as WebSocket
      },
      captureFactory: ({ onFrame }) => {
        const c = new FakeCapture(onFrame)
        captures.push(c)
        return c
      },
      ...extra,
    })
  }

  it('纯沉默多久都不建上行连接；开口后连预滚帧一起建连发送', async () => {
    const onFinal = vi.fn()
    const session = makeContinuousSession({ onFinal })
    expect(await session.start()).toBe(true)
    expect(session.state.value).toBe('recording')

    for (let i = 0; i < 200; i += 1) captures[0].emit(QUIET)
    expect(sockets.length, '纯沉默不得建立识别上行').toBe(0)

    captures[0].emit(QUIET)
    for (let i = 0; i < 4; i += 1) captures[0].emit(LOUD)
    expect(sockets.length, '开口后应建立上行').toBe(1)
    sockets[0].open()
    await Promise.resolve()
    expect(sockets[0].sentBinary).toBeGreaterThanOrEqual(4)

    for (let i = 0; i < 12; i += 1) captures[0].emit(QUIET)
    await Promise.resolve()
    await Promise.resolve()
    expect(sockets[0].sentText.some((t) => t.includes('"end"'))).toBe(true)
    expect(onFinal).not.toHaveBeenCalled()
  })

  it('识别中途取消（cancel/dispose）发 cancel 帧而不发 end，绝不触发 onFinal', async () => {
    const onFinal = vi.fn()
    const session = makeContinuousSession({ onFinal })
    await session.start()
    for (let i = 0; i < 4; i += 1) captures[0].emit(LOUD)
    sockets[0].open()
    await Promise.resolve()

    await session.stop('cancel')
    expect(sockets[0].sentText.some((t) => t.includes('"cancel"'))).toBe(true)
    expect(sockets[0].sentText.some((t) => t.includes('"end"'))).toBe(false)
    expect(onFinal).not.toHaveBeenCalled()
  })
})

class FakeSession {
  state = { value: 'idle' as 'idle' | 'connecting' | 'recording' }
  starts = 0
  stops: string[] = []
  constructor(readonly opts: {
    onFinal?: () => void
    onIgnored?: () => void
    onNotice?: (m: string, s: boolean, code?: string) => void
  }) {}
  async start(): Promise<boolean> {
    this.starts += 1
    this.state.value = 'recording'
    return true
  }
  async stop(reason = 'manual'): Promise<void> {
    this.stops.push(reason)
    this.state.value = 'idle'
  }
  dispose(): void {}
}

class FakePlayer {
  playing = false
  onIdle() { return () => {} }
  enqueue() { this.playing = true }
  markDone() {}
  stop() { this.playing = false }
  resetCall() {}
  unlock() {}
  isPlaying() { return this.playing }
  currentSpeechId() { return null }
  wasStreamed() { return false }
  interrupt() { this.stop() }
}

describe('安卓通话状态机保活策略', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  function makeMachine() {
    const sessions: FakeSession[] = []
    const snapshots: CallSnapshot[] = []
    const deps: CallDependencies = {
      createSession: (opts) => {
        const s = new FakeSession(opts)
        sessions.push(s)
        return s as never
      },
      createDownlink: () => ({ connect() {}, dispose() {}, sendText: () => true }),
      player: new FakePlayer() as never,
      onError: () => {},
      onSnapshot: (s) => snapshots.push(s),
      refreshConversation: () => {},
    }
    const machine = createCallMachine(deps)
    return { machine, sessions, snapshots }
  }

  it('识别超时/限流软故障保持通话不退挂，退避后自动恢复聆听', async () => {
    vi.useFakeTimers()
    const { machine, sessions } = makeMachine()
    await machine.start()
    expect(sessions).toHaveLength(1)

    sessions[0].opts.onNotice?.('语音识别超时了，请检查网络后再试', false, 'asr_timeout')
    expect(machine.state.value, '超时软故障不得挂断通话').not.toBe('idle')
    expect(machine.error.value).toBe('')
    expect(machine.notice.value).toContain('超时')

    await vi.advanceTimersByTimeAsync(1100)
    await vi.advanceTimersByTimeAsync(10)
    expect(sessions[0].starts, '退避后应重新开启聆听').toBe(2)
    expect(machine.state.value).toBe('listening')
    machine.stop()
  })

  it('密钥无效等硬故障仍结束通话并给出明确原因', async () => {
    const { machine, sessions } = makeMachine()
    await machine.start()
    sessions[0].opts.onNotice?.('识别密钥无效', false, 'asr_auth_failed')
    expect(machine.state.value).toBe('idle')
    expect(machine.error.value).toContain('密钥')
  })

  it('后台闭麦（setMicPaused）取消半句不挂断，回前台恢复收音；挂断会取消未触发的重试', async () => {
    vi.useFakeTimers()
    const { machine, sessions } = makeMachine()
    await machine.start()

    machine.setMicPaused(true)
    expect(sessions[0].stops).toContain('cancel')
    expect(machine.state.value, '后台闭麦不应结束通话').not.toBe('idle')

    machine.setMicPaused(false)
    await vi.advanceTimersByTimeAsync(10)
    expect(sessions[0].starts).toBe(2)

    // 制造一次软故障进入退避等待，随后立即挂断 → 退避定时器必须被取消
    sessions[0].opts.onNotice?.('网络不通', false, 'asr_unreachable')
    machine.stop()
    await vi.advanceTimersByTimeAsync(60000)
    expect(sessions[0].starts, '挂断后不得被迟到退避定时器重新拉起').toBe(2)
    expect(machine.state.value).toBe('idle')
  })
})
