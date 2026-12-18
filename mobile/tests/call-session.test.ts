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
    ensureSession: async () => 's1',
    createSession: (options) => {
      session = new FakeSession(options)
      return session as unknown as CallSession
    },
    createDownlink: (_sessionId, handlers) => {
      downlink.handlers = handlers
      return downlink
    },
    player: player as unknown as PcmPlayer,
    onSessionReady: () => {},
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
