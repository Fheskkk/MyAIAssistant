/** 客户端能量 VAD：与桌面端同参数，按帧累计，不依赖墙钟。 */

export const RMS_DB_FLOOR = -120

export function frameRmsDb(pcm: Int16Array): number {
  if (!pcm.length) return RMS_DB_FLOOR
  let sum = 0
  for (let i = 0; i < pcm.length; i++) sum += pcm[i] * pcm[i]
  const rms = Math.sqrt(sum / pcm.length)
  return rms <= 0 ? RMS_DB_FLOOR : Math.max(RMS_DB_FLOOR, 20 * Math.log10(rms / 32768))
}

export type VadState = 'idle' | 'started' | 'speaking' | 'ended'

export interface VadGateOptions {
  thresholdDb: number
  silenceMs: number
  minSpeechMs: number
  frameMs: number
}

export class VadGate {
  private speaking = false
  private speechMs = 0
  private silenceMs = 0

  constructor(private readonly options: VadGateOptions) {}

  push(pcm: Int16Array, biasDb = 0): VadState {
    const loud = frameRmsDb(pcm) > this.options.thresholdDb + biasDb
    const step = this.options.frameMs
    if (!this.speaking) {
      if (!loud) {
        this.speechMs = 0
        return 'idle'
      }
      this.speechMs += step
      if (this.speechMs < this.options.minSpeechMs) return 'idle'
      this.speaking = true
      this.silenceMs = 0
      return 'started'
    }
    if (loud) {
      this.silenceMs = 0
      return 'speaking'
    }
    this.silenceMs += step
    if (this.silenceMs < this.options.silenceMs) return 'speaking'
    this.reset()
    return 'ended'
  }

  reset(): void {
    this.speaking = false
    this.speechMs = 0
    this.silenceMs = 0
  }
}
