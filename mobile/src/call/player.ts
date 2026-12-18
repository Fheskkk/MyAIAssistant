/** 通话音频输出：PCM16 流式连续排程 + 非流式语音资产顺序播放。 */

import { joinUrl } from '../api/client'
import { settings } from '../stores/settings'

const FIRST_CHUNK_GAP_S = 0.03
const STREAMED_KEYS_MAX = 256

interface PcmHeader {
  speechId: string
  seq: number
  sampleRate: number
  generation?: number
}

function streamKey(speechId: string, seq: number): string {
  return `${speechId}#${seq}`
}

export class PcmPlayer {
  private context: AudioContext | null = null
  private output: GainNode | null = null
  private nextChunkTime = 0
  private sources = new Set<AudioBufferSourceNode>()
  private idleListeners = new Set<() => void>()
  private droppedSpeechIds = new Set<string>()
  private streamedKeys: string[] = []
  private interruptedGeneration: number | null = null
  private lastScheduledSpeechId: string | null = null
  private assetQueue: Promise<void> = Promise.resolve()
  private activeAssetAudio: HTMLAudioElement | null = null
  private assetPending = 0
  private assetStopNotifiers = new Set<() => void>()
  private playbackEpoch = 0

  onIdle(listener: () => void): () => void {
    this.idleListeners.add(listener)
    return () => this.idleListeners.delete(listener)
  }

  private ensureContext(): AudioContext | null {
    if (this.context) return this.context
    try {
      const global = globalThis as unknown as {
        AudioContext?: typeof AudioContext
        webkitAudioContext?: typeof AudioContext
      }
      const Ctor = global.AudioContext ?? global.webkitAudioContext
      if (!Ctor) return null
      this.context = new Ctor()
      void this.context.resume?.().catch(() => undefined)
      return this.context
    } catch {
      return null
    }
  }

  /** 必须在用户点击通话的手势栈内调用，解锁 Android WebView 音频输出。 */
  unlock(): void {
    const context = this.ensureContext()
    void context?.resume?.().catch(() => undefined)
  }

  resume(): void {
    this.unlock()
  }

  enqueue(header: PcmHeader, bytes: ArrayBuffer): void {
    if (!header.speechId) return
    if (this.droppedSpeechIds.has(header.speechId)) return
    if (
      header.generation !== undefined &&
      this.interruptedGeneration !== null &&
      header.generation <= this.interruptedGeneration
    ) return
    const context = this.ensureContext()
    if (!context || !(header.sampleRate > 0)) return
    const sampleCount = Math.floor(bytes.byteLength / 2)
    if (!sampleCount) return
    try {
      if (!this.output) {
        this.output = context.createGain()
        this.output.connect(context.destination)
      }
      const view = new DataView(bytes, 0, sampleCount * 2)
      const floats = new Float32Array(sampleCount)
      for (let i = 0; i < sampleCount; i++) floats[i] = view.getInt16(i * 2, true) / 32768
      const buffer = context.createBuffer(1, sampleCount, header.sampleRate)
      buffer.getChannelData(0).set(floats)
      const source = context.createBufferSource()
      source.buffer = buffer
      source.connect(this.output)
      const now = context.currentTime
      const startAt = this.nextChunkTime > now
        ? this.nextChunkTime
        : now + FIRST_CHUNK_GAP_S
      this.nextChunkTime = startAt + buffer.duration
      source.onended = () => {
        const drained = this.sources.delete(source) && this.sources.size === 0
        try { source.disconnect() } catch { /* 已断开 */ }
        if (drained) this.notifyIdle()
      }
      source.start(startAt)
      this.sources.add(source)
      this.lastScheduledSpeechId = header.speechId
      const key = streamKey(header.speechId, header.seq)
      if (!this.streamedKeys.includes(key)) {
        this.streamedKeys.push(key)
        if (this.streamedKeys.length > STREAMED_KEYS_MAX) this.streamedKeys.shift()
      }
    } catch {
      /* 单块失败不中断通话文本与后续音频 */
    }
  }

  /** 非流式 TTS：资产帧到达后串行拉取并播放；失败跳过该句。 */
  enqueueAsset(assetId: string): void {
    if (!assetId) return
    const epoch = this.playbackEpoch
    this.assetPending += 1
    this.assetQueue = this.assetQueue.then(async () => {
      if (epoch !== this.playbackEpoch) return
      let objectUrl = ''
      let audio: HTMLAudioElement | null = null
      try {
        const response = await fetch(joinUrl(settings.serverBase, `assets/${encodeURIComponent(assetId)}`), {
          headers: settings.apiToken ? { Authorization: `Bearer ${settings.apiToken}` } : undefined,
        })
        if (!response.ok || epoch !== this.playbackEpoch) return
        const blob = await response.blob()
        if (epoch !== this.playbackEpoch) return
        objectUrl = URL.createObjectURL(blob)
        audio = new Audio(objectUrl)
        this.activeAssetAudio = audio
        await new Promise<void>((resolve) => {
          let settled = false
          const finish = () => {
            if (settled) return
            settled = true
            audio!.onended = null
            audio!.onerror = null
            this.assetStopNotifiers.delete(finish)
            if (this.activeAssetAudio === audio) this.activeAssetAudio = null
            if (objectUrl) URL.revokeObjectURL(objectUrl)
            resolve()
          }
          if (epoch !== this.playbackEpoch) {
            finish()
            return
          }
          this.assetStopNotifiers.add(finish)
          audio!.onended = finish
          audio!.onerror = finish
          void audio!.play().catch(finish)
        })
      } catch {
        if (objectUrl) URL.revokeObjectURL(objectUrl)
        if (this.activeAssetAudio === audio) this.activeAssetAudio = null
        /* 语音资产是增强面：拉取或播放失败不阻断后续对话 */
      }
    }).then(() => {
      // 旧播放代次的收尾不得减少新一次通话/新打断后的待播计数。
      if (epoch !== this.playbackEpoch) return
      this.assetPending = Math.max(0, this.assetPending - 1)
      if (this.sources.size === 0 && this.assetPending === 0) this.notifyIdle()
    })
  }

  markDone(_event: { speechId: string; seq: number }): void {}

  wasStreamed(speechId: string | undefined, seq: number | undefined): boolean {
    return !!speechId && typeof seq === 'number' &&
      this.streamedKeys.includes(streamKey(speechId, seq))
  }

  currentSpeechId(): string | null {
    return this.sources.size > 0 ? this.lastScheduledSpeechId : null
  }

  isPlaying(): boolean {
    return this.sources.size > 0 || this.assetPending > 0
  }

  stop(): void {
    this.playbackEpoch += 1
    this.assetQueue = Promise.resolve()
    for (const source of this.sources) {
      try {
        source.onended = null
        source.stop()
      } catch { /* 已结束 */ }
      try { source.disconnect() } catch { /* 已断开 */ }
    }
    this.sources.clear()
    this.assetPending = 0
    for (const finish of [...this.assetStopNotifiers]) {
      try { finish() } catch { /* 已结束 */ }
    }
    this.assetStopNotifiers.clear()
    if (this.activeAssetAudio) {
      const audio = this.activeAssetAudio
      this.activeAssetAudio = null
      try {
        audio.onended = null
        audio.onerror = null
        audio.pause()
        audio.currentTime = 0
      } catch { /* 已释放 */ }
    }
    if (this.lastScheduledSpeechId) this.droppedSpeechIds.add(this.lastScheduledSpeechId)
    this.lastScheduledSpeechId = null
    this.nextChunkTime = 0
  }

  /** 新一次通话复用同一播放器，但清除上一轮的迟到块抑制。 */
  resetCall(): void {
    this.stop()
    this.droppedSpeechIds.clear()
    this.interruptedGeneration = null
    this.streamedKeys = []
    this.assetQueue = Promise.resolve()
  }

  interrupt(speechId: string | null, generation?: number): void {
    this.stop()
    if (speechId) this.droppedSpeechIds.add(speechId)
    if (typeof generation === 'number') {
      this.interruptedGeneration = this.interruptedGeneration === null
        ? generation
        : Math.max(this.interruptedGeneration, generation)
    }
  }

  private notifyIdle(): void {
    for (const listener of [...this.idleListeners]) {
      try { listener() } catch { /* 单个订阅失败不影响其他订阅 */ }
    }
  }
}
