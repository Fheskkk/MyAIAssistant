import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { packUplinkFrame } from '../src/call/session'
import { PcmPlayer } from '../src/call/player'
import { VadGate } from '../src/call/vad'
import { Pcm16Resampler } from '../src/call/resample'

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

  createBuffer(_channels: number, length: number, sampleRate: number) {
    const data = new Float32Array(length)
    return { duration: length / sampleRate, getChannelData: () => data }
  }

  createBufferSource() {
    const source = new FakeSource()
    this.sources.push(source)
    return source
  }

  resume() {
    return Promise.resolve()
  }
}

function pcm(samples = 100): ArrayBuffer {
  const buffer = new ArrayBuffer(samples * 2)
  const view = new DataView(buffer)
  for (let i = 0; i < samples; i++) view.setInt16(i * 2, 1000, true)
  return buffer
}

beforeEach(() => {
  FakeAudioContext.created = []
  vi.stubGlobal('AudioContext', FakeAudioContext)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('通话上行音频', () => {
  it('打包 MAAS 头、采样率和小端 PCM16', () => {
    const frame = packUplinkFrame(new Int16Array([1, -2]), 16000)
    const bytes = new Uint8Array(frame)
    const view = new DataView(frame)

    expect([...bytes.slice(0, 4)]).toEqual([0x4d, 0x41, 0x41, 0x53])
    expect(view.getUint32(4, true)).toBe(16000)
    expect(view.getInt16(8, true)).toBe(1)
    expect(view.getInt16(10, true)).toBe(-2)
    expect(frame.byteLength).toBe(12)
  })

  it('48kHz PCM 降采样为 16kHz，块边界不丢样本', () => {
    const resampler = new Pcm16Resampler(48000, 16000)
    const input = new Int16Array(4800)
    for (let i = 0; i < input.length; i++) input[i] = i % 1000
    const first = resampler.process(input.slice(0, 2400))
    const second = resampler.process(input.slice(2400))
    const output = [...first, ...second]

    expect(output).toHaveLength(1600)
    expect(output[1]).toBe(input[3])
    expect(output.at(-1)).toBe(input[4797])
  })

  it('连续说话后静音达到阈值只产生一次 ended', () => {
    const gate = new VadGate({
      thresholdDb: -40,
      silenceMs: 1000,
      minSpeechMs: 200,
      frameMs: 32,
    })
    const loud = new Int16Array(512).fill(1000)
    const silent = new Int16Array(512)
    const states: string[] = []

    for (let i = 0; i < 10; i++) states.push(gate.push(loud))
    for (let i = 0; i < 40; i++) states.push(gate.push(silent))

    expect(states).toContain('started')
    expect(states.filter((state) => state === 'ended')).toHaveLength(1)
    expect(states.indexOf('started')).toBeLessThan(states.indexOf('ended'))
  })
})

describe('通话 PCM 播放器', () => {
  it('连续排程并在最后一块自然结束后通知 idle', () => {
    const player = new PcmPlayer()
    const idle = vi.fn()
    player.onIdle(idle)

    player.enqueue({ speechId: 'sp_1', seq: 0, sampleRate: 1000 }, pcm())
    player.enqueue({ speechId: 'sp_1', seq: 1, sampleRate: 1000 }, pcm())

    const ctx = FakeAudioContext.created[0]
    expect(ctx.sources).toHaveLength(2)
    expect(ctx.sources[1].startedAt).toBeCloseTo(0.13)
    expect(player.isPlaying()).toBe(true)
    expect(player.wasStreamed('sp_1', 0)).toBe(true)

    ctx.sources[0].onended?.()
    expect(idle).not.toHaveBeenCalled()
    ctx.sources[1].onended?.()
    expect(idle).toHaveBeenCalledTimes(1)
    expect(player.isPlaying()).toBe(false)
  })

  it('stop 立即清空播放并丢弃同一句迟到音频，新语音句仍可播放', () => {
    const player = new PcmPlayer()
    player.enqueue({ speechId: 'sp_old', seq: 0, sampleRate: 1000 }, pcm())
    const oldSource = FakeAudioContext.created[0].sources[0]

    player.stop()
    oldSource.onended?.()
    expect(player.isPlaying()).toBe(false)

    player.enqueue({ speechId: 'sp_old', seq: 1, sampleRate: 1000 }, pcm())
    expect(FakeAudioContext.created[0].sources).toHaveLength(1)

    player.enqueue({ speechId: 'sp_new', seq: 0, sampleRate: 1000 }, pcm())
    expect(FakeAudioContext.created[0].sources).toHaveLength(2)
    expect(player.currentSpeechId()).toBe('sp_new')
  })
})
