import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { setCompanionMouthMock } = vi.hoisted(() => ({
  setCompanionMouthMock: vi.fn(),
}))

vi.mock('../src/stores/companion', () => ({
  setCompanionMouth: setCompanionMouthMock,
}))

class FakeSource {
  buffer: { duration: number } | null = null
  onended: (() => void) | null = null
  startedAt: number | null = null
  stopped = false

  connect(): void {}
  disconnect(): void {}
  start(at: number): void {
    this.startedAt = at
  }
  stop(): void {
    this.stopped = true
  }
}

class FakeAudioContext {
  static created: FakeAudioContext[] = []

  destination = {}
  currentTime = 0
  state = 'running'
  sources: FakeSource[] = []

  constructor() {
    FakeAudioContext.created.push(this)
  }

  createGain() {
    return { connect(): void {} }
  }

  createAnalyser() {
    return {
      fftSize: 2048,
      connect(): void {},
      disconnect(): void {},
      getFloatTimeDomainData(): void {},
    }
  }

  createBuffer(_channels: number, length: number, sampleRate: number) {
    const data = new Float32Array(length)
    return {
      duration: length / sampleRate,
      getChannelData: () => data,
    }
  }

  createBufferSource() {
    const source = new FakeSource()
    this.sources.push(source)
    return source
  }

  createMediaElementSource() {
    return { connect(): void {}, disconnect(): void {} }
  }

  resume() {
    return Promise.resolve()
  }
}

function pcm(values: number[], samples = 100): ArrayBuffer {
  const buffer = new ArrayBuffer(samples * 2)
  const view = new DataView(buffer)
  for (let i = 0; i < samples; i++) {
    view.setInt16(i * 2, values[i % values.length] ?? 0, true)
  }
  return buffer
}

beforeEach(() => {
  vi.resetModules()
  vi.clearAllMocks()
  FakeAudioContext.created = []
  vi.stubGlobal('AudioContext', FakeAudioContext)
  vi.stubGlobal('requestAnimationFrame', () => 1)
  vi.stubGlobal('cancelAnimationFrame', () => {})
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('流式音频播放队列', () => {
  it('按入队顺序连续排程，并在排空时通知 idle', async () => {
    const voice = await import('../src/stores/voice')

    voice.enqueuePcm({ speechId: 'sp_1', seq: 0, sampleRate: 1000 }, pcm([1]))
    voice.enqueuePcm({ speechId: 'sp_1', seq: 1, sampleRate: 1000 }, pcm([2]))

    expect(voice.isPlaying()).toBe(true)
    expect(voice.currentSpeechId()).toBe('sp_1')
    expect(voice.wasStreamed('sp_1', 0)).toBe(true)
    expect(voice.wasStreamed('sp_1', 99)).toBe(false)

    const ctx = FakeAudioContext.created[0]
    expect(ctx.sources).toHaveLength(2)
    expect(ctx.sources[0].startedAt).toBeCloseTo(0.03)
    expect(ctx.sources[1].startedAt).toBeCloseTo(0.13)

    const idle = vi.fn()
    const unsubscribe = voice.onPlaybackIdle(idle)

    ctx.sources[0].onended?.()
    expect(idle).not.toHaveBeenCalled()

    ctx.sources[1].onended?.()
    expect(idle).toHaveBeenCalledTimes(1)
    expect(setCompanionMouthMock).toHaveBeenCalledWith(0)
    unsubscribe()
  })

  it('强制清队立即口型归位，旧 source 的迟到结束回调不再驱动状态', async () => {
    const voice = await import('../src/stores/voice')
    voice.enqueuePcm({ speechId: 'sp_old', seq: 0, sampleRate: 1000 }, pcm([1]))
    const source = FakeAudioContext.created[0].sources[0]

    voice.clearAudioQueue()
    expect(setCompanionMouthMock).toHaveBeenLastCalledWith(0)
    const callsAfterClear = setCompanionMouthMock.mock.calls.length
    source.onended?.()

    expect(setCompanionMouthMock).toHaveBeenCalledTimes(callsAfterClear)
  })

  it('清队后丢弃同 speechId 的迟到块，新 speechId 正常入队', async () => {
    const voice = await import('../src/stores/voice')

    voice.enqueuePcm({ speechId: 'sp_1', seq: 0, sampleRate: 1000 }, pcm([1]))
    voice.clearAudioQueue()
    expect(voice.isPlaying()).toBe(false)

    voice.enqueuePcm({ speechId: 'sp_1', seq: 1, sampleRate: 1000 }, pcm([1]))
    expect(voice.isPlaying()).toBe(false)

    voice.enqueuePcm({ speechId: 'sp_2', seq: 0, sampleRate: 1000 }, pcm([1]))
    expect(voice.isPlaying()).toBe(true)
    expect(voice.currentSpeechId()).toBe('sp_2')
  })

  it('打断递增音频代次并清掉旧轮', async () => {
    const voice = await import('../src/stores/voice')

    voice.enqueuePcm({ speechId: 'sp_1', seq: 0, sampleRate: 1000 }, pcm([1]))
    const epoch = voice.incomingAudioEpoch.value

    voice.interruptPlayback('sp_1')

    expect(voice.incomingAudioEpoch.value).toBe(epoch + 1)
    expect(voice.isPlaying()).toBe(false)

    voice.enqueuePcm({ speechId: 'sp_1', seq: 1, sampleRate: 1000 }, pcm([1]))
    expect(voice.isPlaying()).toBe(false)

    voice.enqueuePcm({ speechId: 'sp_2', seq: 0, sampleRate: 1000 }, pcm([1]))
    expect(voice.isPlaying()).toBe(true)
  })

  it('记录首音延迟；队列排空后新句到达记 underrun（同句后续块不重复计）', async () => {
    const voice = await import('../src/stores/voice')
    voice.resetPlaybackMetrics()

    voice.enqueuePcm({ speechId: 'sp_1', seq: 0, sampleRate: 1000 }, pcm([1]))
    expect(voice.playbackMetrics.value.firstAudioMs).toBe(30)

    const ctx = FakeAudioContext.created[0]
    voice.markSpeechDone('sp_1', 0)
    ctx.sources[0].onended?.()

    voice.enqueuePcm({ speechId: 'sp_1', seq: 1, sampleRate: 1000 }, pcm([1]))
    expect(voice.playbackMetrics.value.underruns).toBe(1)

    voice.enqueuePcm({ speechId: 'sp_1', seq: 1, sampleRate: 1000 }, pcm([2]))
    expect(voice.playbackMetrics.value.underruns).toBe(1)
    expect(voice.playbackMetrics.value.sentences).toBe(2)
  })

  it('队列已排空后迟到的新句只留静音空隙，不叠在旧音频上', async () => {
    const voice = await import('../src/stores/voice')
    voice.resetPlaybackMetrics()

    voice.enqueuePcm({ speechId: 'sp_1', seq: 0, sampleRate: 1000 }, pcm([1]))
    const ctx = FakeAudioContext.created[0]
    voice.markSpeechDone('sp_1', 0)
    ctx.sources[0].onended?.()

    ctx.currentTime = 0.5
    voice.enqueuePcm({ speechId: 'sp_1', seq: 1, sampleRate: 1000 }, pcm([1]))

    expect(ctx.sources[1].startedAt).toBeCloseTo(0.53)
    expect(ctx.sources[1].startedAt).toBeGreaterThan(ctx.sources[0].startedAt ?? 0)
    expect(voice.playbackMetrics.value.lastGapMs).toBe(400)
  })
})

describe('插话取消与音频代次', () => {
  it('打断后旧轮迟到块丢弃，确认回执清除待确认态', async () => {
    const voice = await import('../src/stores/voice')
    voice.resetPlaybackMetrics()

    voice.enqueuePcm({ speechId: 'sp_old', seq: 0, sampleRate: 1000 }, pcm([1]))
    expect(voice.isPlaying()).toBe(true)

    voice.interruptPlayback('sp_old')
    expect(voice.interruptPending.value).toBe('sp_old')
    expect(voice.isPlaying()).toBe(false)
    expect(voice.lateAudioDropped.value).toBe(0)
    expect(typeof voice.interruptLatencyMs.value).toBe('number')

    // 旧轮迟到块（同一 speechId）被丢弃并计数
    voice.enqueuePcm({ speechId: 'sp_old', seq: 1, sampleRate: 1000 }, pcm([1]))
    expect(voice.lateAudioDropped.value).toBe(1)
    expect(voice.isPlaying()).toBe(false)

    voice.confirmInterrupt('sp_old')
    expect(voice.interruptPending.value).toBeNull()
    expect(voice.lateAudioDropped.value).toBe(1)

    // 服务端确认取消后，新一代 speechId 才进入播放
    voice.enqueuePcm({ speechId: 'sp_new', seq: 0, sampleRate: 1000 }, pcm([1]))
    expect(voice.isPlaying()).toBe(true)
    expect(voice.currentSpeechId()).toBe('sp_new')
  })

  it('连续快速插话代次单调递增，两轮迟到音频均被丢弃', async () => {
    const voice = await import('../src/stores/voice')
    voice.resetPlaybackMetrics()

    voice.enqueuePcm({ speechId: 'sp_1', seq: 0, sampleRate: 1000 }, pcm([1]))
    const epoch0 = voice.incomingAudioEpoch.value

    voice.interruptPlayback('sp_1')
    const epoch1 = voice.incomingAudioEpoch.value
    voice.interruptPlayback('sp_2')
    const epoch2 = voice.incomingAudioEpoch.value

    expect(epoch1).toBe(epoch0 + 1)
    expect(epoch2).toBe(epoch0 + 2)
    expect(voice.interruptPending.value).toBe('sp_2')

    voice.enqueuePcm({ speechId: 'sp_1', seq: 1, sampleRate: 1000 }, pcm([1]))
    voice.enqueuePcm({ speechId: 'sp_2', seq: 0, sampleRate: 1000 }, pcm([1]))
    expect(voice.isPlaying()).toBe(false)
    expect(voice.lateAudioDropped.value).toBe(2)

    voice.confirmInterrupt('sp_2')
    voice.enqueuePcm({ speechId: 'sp_3', seq: 0, sampleRate: 1000 }, pcm([1]))
    expect(voice.isPlaying()).toBe(true)
  })

  it('取消确认后按 generation 丢弃旧代次块（即使 speechId 不同）', async () => {
    const voice = await import('../src/stores/voice')
    voice.resetPlaybackMetrics()

    voice.interruptPlayback('sp_old')
    voice.confirmInterrupt('sp_old', 4)

    voice.enqueuePcm(
      { speechId: 'sp_other', seq: 0, sampleRate: 1000, generation: 4 },
      pcm([1]),
    )
    expect(voice.isPlaying()).toBe(false)
    expect(voice.lateAudioDropped.value).toBe(1)

    voice.enqueuePcm(
      { speechId: 'sp_other', seq: 1, sampleRate: 1000, generation: 5 },
      pcm([1]),
    )
    expect(voice.isPlaying()).toBe(true)
  })

  it('迟到的旧轮打断确认不会清掉已开始的新代次', async () => {
    const voice = await import('../src/stores/voice')
    voice.resetPlaybackMetrics()

    voice.enqueuePcm({ speechId: 'sp_old', seq: 0, sampleRate: 1000 }, pcm([1]))
    voice.interruptPlayback('sp_old')
    voice.confirmInterrupt('sp_old')

    voice.enqueuePcm({ speechId: 'sp_new', seq: 0, sampleRate: 1000 }, pcm([1]))
    const epoch = voice.incomingAudioEpoch.value

    // 服务端旧轮的重复/迟到 user_activity
    voice.interruptPlayback('sp_old')

    expect(voice.isPlaying()).toBe(true)
    expect(voice.currentSpeechId()).toBe('sp_new')
    expect(voice.incomingAudioEpoch.value).toBe(epoch)
  })
})
