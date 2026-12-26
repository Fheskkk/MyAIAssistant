import { describe, expect, it, vi } from 'vitest'

import { createCallMachine, type CallDependencies, type CallSnapshot } from '../src/call/machine'
import type { CallSession } from '../src/call/session'
import type { AudioChunkHeader, AudioDoneEvent, StreamHandlers, UserActivityEvent } from '../src/ws/stream'
import type { PcmPlayer } from '../src/call/player'

class FakeSession {
  state = { value: 'idle' as 'idle' | 'connecting' | 'recording' }
  starts = 0
  stops: Array<'manual' | 'vad' | 'cancel'> = []
  disposed = false

  constructor(readonly options: {
    onFinal?: () => void
    onIgnored?: () => void
    onFailure?: (message: string) => void
  }) {}

  async start(): Promise<boolean> {
    this.starts += 1
    this.state.value = 'recording'
    return true
  }

  async stop(reason: 'manual' | 'vad' | 'cancel' = 'manual'): Promise<void> {
    this.stops.push(reason)
    this.state.value = 'idle'
    if (reason !== 'cancel') this.options.onFinal?.()
  }

  dispose(): void {
    this.disposed = true
  }
}

class FakePlayer {
  playing = false
  idleListeners: Array<() => void> = []
  stopped = 0
  queued: Array<{ header: AudioChunkHeader; bytes: ArrayBuffer }> = []

  onIdle(listener: () => void): () => void {
    this.idleListeners.push(listener)
    return () => {
      this.idleListeners = this.idleListeners.filter((item) => item !== listener)
    }
  }

  enqueue(header: AudioChunkHeader, bytes: ArrayBuffer): void {
    this.queued.push({ header, bytes })
    this.playing = true
  }

  async playAsset(): Promise<void> {
    this.playing = true
  }

  markDone(): void {}

  stop(): void {
    this.stopped += 1
    this.playing = false
  }

  resetCall(): void {}

  unlock(): void {}

  isPlaying(): boolean {
    return this.playing
  }

  currentSpeechId(): string | null {
    return this.playing ? 'sp_1' : null
  }

  wasStreamed(): boolean {
    return false
  }

  interrupt(): void {
    this.stop()
  }

  finishPlayback(): void {
    this.playing = false
    for (const listener of [...this.idleListeners]) listener()
  }
}

class FakeDownlink {
  handlers: StreamHandlers = {}
  sent: string[] = []
  disposed = false

  connect(): void {}
  dispose(): void {
    this.disposed = true
  }

  sendText(text: string): boolean {
    this.sent.push(text)
    return true
  }

  emitDelta(delta: string): void {
    this.handlers.onDelta?.(delta)
  }

  emitDone(): void {
    this.handlers.onDone?.()
  }

  emitDiscarded(): void {
    this.handlers.onAsrDiscarded?.()
  }

  emitAudioBinary(): void {
    const header: AudioChunkHeader = {
      speechId: 'sp_1', seq: 0, sampleRate: 16000, channels: 1, encoding: 'pcm16',
    }
    this.handlers.onAudioChunk?.(header)
    this.handlers.onAudioBinary?.(header, new ArrayBuffer(4))
  }

  emitAudioDone(): void {
    const event: AudioDoneEvent = { speechId: 'sp_1', seq: 0 }
    this.handlers.onAudioDone?.(event)
  }

  emitUserActivity(event: UserActivityEvent): void {
    this.handlers.onUserActivity?.(event)
  }
}

function setup() {
  let session: FakeSession | null = null
  const downlink = new FakeDownlink()
  const player = new FakePlayer()
  const snapshots: CallSnapshot[] = []
  const dependencies: CallDependencies = {
    createSession: (options) => {
      session = new FakeSession(options)
      return session as unknown as CallSession
    },
    createDownlink: (handlers) => {
      downlink.handlers = handlers
      return downlink
    },
    player: player as unknown as PcmPlayer,
    onError: () => {},
    onSnapshot: (snapshot) => snapshots.push(snapshot),
    refreshConversation: () => {},
  }
  const machine = createCallMachine(dependencies)
  return {
    machine,
    downlink,
    player,
    snapshots,
    get session() {
      return session
    },
  }
}

async function expectListening(machine: ReturnType<typeof createCallMachine>): Promise<void> {
  await vi.waitFor(() => expect(machine.state.value).toBe('listening'))
}

describe('通话状态机', () => {
  it('启动后进入聆听，VAD final 后进入思考，回复与音频排空后自动重新聆听', async () => {
    const ctx = setup()
    await ctx.machine.start()
    expect(ctx.machine.state.value).toBe('listening')
    expect(ctx.session?.starts).toBe(1)

    await ctx.session?.stop('vad')
    expect(ctx.machine.state.value).toBe('thinking')

    ctx.downlink.emitDelta('你好')
    ctx.downlink.emitAudioBinary()
    ctx.downlink.emitAudioDone()
    ctx.downlink.emitDone()
    expect(ctx.machine.state.value).toBe('speaking')
    expect(ctx.session?.starts).toBe(1)

    ctx.player.finishPlayback()
    await expectListening(ctx.machine)
    expect(ctx.session?.starts).toBe(2)
  })

  it('空回合丢弃后立即重新聆听，不等待回复 done', async () => {
    const ctx = setup()
    await ctx.machine.start()
    await ctx.session?.stop('vad')

    ctx.downlink.emitDiscarded()
    await expectListening(ctx.machine)

    expect(ctx.session?.starts).toBe(2)
  })

  it('挂断停止采集、下行和播放；之后迟到的 done 与播放空闲不再重开麦', async () => {
    const ctx = setup()
    await ctx.machine.start()
    await ctx.session?.stop('vad')

    ctx.machine.stop()
    const startsAfterStop = ctx.session?.starts ?? 0
    ctx.downlink.emitDone()
    ctx.player.finishPlayback()
    await Promise.resolve()

    expect(ctx.machine.state.value).toBe('idle')
    expect(ctx.session?.stops.at(-1)).toBe('cancel')
    expect(ctx.downlink.disposed).toBe(true)
    expect(ctx.player.stopped).toBeGreaterThan(0)
    expect(ctx.session?.starts).toBe(startsAfterStop)
  })

  it('打断取消当前回答并立即进入聆听，user_activity 不重复触发轮次', async () => {
    const ctx = setup()
    await ctx.machine.start()
    await ctx.session?.stop('vad')
    ctx.downlink.emitDelta('回答')
    ctx.downlink.emitAudioBinary()

    await ctx.machine.interrupt()

    expect(ctx.downlink.sent.some((text) => text.includes('interrupt'))).toBe(true)
    expect(ctx.session?.starts).toBe(2)
    expect(ctx.machine.state.value).toBe('listening')

    ctx.downlink.emitUserActivity({ interruptedSpeechId: 'sp_1', generation: 1 })
    expect(ctx.session?.starts).toBe(2)
  })

  it('启动失败回到 idle 并报告错误，不保留半开连接', async () => {
    let created: FakeSession | null = null
    const downlink = new FakeDownlink()
    const player = new FakePlayer()
    const machine = createCallMachine({
      ensureSession: async () => 's1',
      createSession: (options) => {
        created = new FakeSession(options)
        created.start = async () => false
        return created as unknown as CallSession
      },
      createDownlink: (_sessionId, handlers) => {
        downlink.handlers = handlers
        return downlink
      },
      player: player as unknown as PcmPlayer,
      onSessionReady: () => {},
      onError: () => {},
      refreshConversation: () => {},
    })

    await machine.start()

    expect(machine.state.value).toBe('idle')
    expect(created?.disposed).toBe(true)
    expect(downlink.disposed).toBe(true)
  })
})

describe('通话编排的失败原因与非致命提示', () => {
  function setupReasonMachine(opts?: { failFirstStartWith?: string }) {
    const errors: string[] = []
    const sessions: Array<{ startCount: number; opts: Record<string, unknown>; session: CallSession }> = []
    const downlinkHandlers: StreamHandlers[] = []
    const player = new FakePlayer()
    let first = true
    const machine = createCallMachine({
      createSession: (options) => {
        const holder: { startCount: number; opts: Record<string, unknown>; session: CallSession } = {
          startCount: 0,
          opts: options as unknown as Record<string, unknown>,
          session: null as unknown as CallSession,
        }
        const session: CallSession = {
          state: { value: 'idle' } as CallSession['state'],
          async start() {
            holder.startCount += 1
            const hook = first ? opts?.failFirstStartWith : undefined
            first = false
            if (hook) {
              session.state.value = 'idle'
              ;(options as { onNotice?: (m: string, s: boolean) => void }).onNotice?.(hook, false)
              return false
            }
            session.state.value = 'recording'
            return true
          },
          async stop() {
            session.state.value = 'idle'
          },
          dispose() {},
        }
        holder.session = session
        sessions.push(holder)
        return session
      },
      createDownlink: (handlers) => {
        downlinkHandlers.push(handlers)
        return { connect() {}, dispose() {}, sendText: () => true }
      },
      player: player as unknown as PcmPlayer,
      onError: (m) => { errors.push(m) },
      refreshConversation: () => {},
    })
    return { machine, errors, sessions, downlinkHandlers }
  }

  it('「没听清」软提示不结束通话、立即自动重新收音，并把原因放在 notice 而非 error', async () => {
    const ctx = setupReasonMachine()
    await ctx.machine.start()
    expect(ctx.machine.state.value).toBe('listening')

    const onNotice = ctx.sessions[0].opts.onNotice as (m: string, s: boolean) => void
    onNotice('没有听清说话声，请靠近手机再说一次', true)

    await vi.waitFor(() => expect(ctx.sessions[0].startCount).toBe(2))
    await vi.waitFor(() => expect(ctx.machine.state.value).toBe('listening'))
    expect(ctx.machine.notice.value).toContain('没有听清')
    expect(ctx.machine.error.value).toBe('')
    ctx.machine.dispose()
  })

  it('录音中识别密钥无效硬故障：结束通话并保留具体原因，不被重拨失败文案覆盖', async () => {
    const ctx = setupReasonMachine()
    await ctx.machine.start()

    const onNotice = ctx.sessions[0].opts.onNotice as (m: string, s: boolean) => void
    onNotice('语音识别失败：识别渠道的 API Key 无效', false)
    await vi.waitFor(() => expect(ctx.machine.state.value).toBe('idle'))

    expect(ctx.machine.error.value).toBe('语音识别失败：识别渠道的 API Key 无效')
    expect(ctx.errors).toContain('语音识别失败：识别渠道的 API Key 无效')
    expect(ctx.sessions[0].startCount, '硬故障后不得自动重新发起收音').toBe(1)
    ctx.machine.dispose()
  })

  it('首轮启动因密钥未设失败时展示真实原因，而不是「无法启动麦克风或语音连接」', async () => {
    const ctx = setupReasonMachine({ failFirstStartWith: '语音识别 API Key 未设置，请在电脑端填写密钥' })
    await ctx.machine.start()

    expect(ctx.machine.state.value).toBe('idle')
    expect(ctx.machine.error.value).toBe('语音识别 API Key 未设置，请在电脑端填写密钥')
    expect(ctx.machine.error.value).not.toContain('无法启动麦克风或语音连接')
    ctx.machine.dispose()
  })

  it('TTS 播报失败通过 speech_notice 到达时只更新 notice，不改变通话状态', async () => {
    const ctx = setupReasonMachine()
    await ctx.machine.start()
    expect(ctx.machine.state.value).toBe('listening')

    ctx.downlinkHandlers[0].onSpeechNotice?.({ kind: 'tts', code: 'tts_timeout', message: '语音播报失败：合成超时' })
    expect(ctx.machine.notice.value).toBe('语音播报失败：合成超时')
    expect(ctx.machine.state.value).toBe('listening')
    ctx.machine.dispose()
  })
})
