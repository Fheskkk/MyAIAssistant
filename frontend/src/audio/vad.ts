/**
 * audio/vad ——客户端能量 VAD。
 *
 * 纯函数 + 状态机：零 DOM、零 WebAudio，输入即上行同一份 Int16 帧（useAudioCapture 产物），
 * vitest 直测。计时按帧累计（frameMs × 帧数），不读墙钟——假时钟/真时钟同值。
 *
 *   idle ──响帧累计 ≥ minSpeechMs──▶ 'started'（只此一帧）──▶ speaking
 *   speaking ──静帧──▶ trailing（静音计时；对外仍报 'speaking'）
 *   trailing ──响帧──▶ speaking（静音计时清零）
 *   trailing ──静音累计 ≥ silenceMs──▶ 'ended'（只此一帧）──▶ idle
 *   idle 里的静帧清零响段累计（短于 minSpeechMs 的抖动不产 started）。
 *
 * 可选 WASM/模型 VAD 不在本实现）。
 */

/** 全零帧的 dBFS 下限（有限值，不产 -Infinity/NaN；Int16 最小非零 RMS ≈ -96 dBFS） */
export const RMS_DB_FLOOR = -120

/** Int16 帧 → dBFS：20·log10(RMS / 32768)；空帧/全零帧 → RMS_DB_FLOOR */
export function frameRmsDb(pcm: Int16Array): number {
  const n = pcm.length
  if (!n) return RMS_DB_FLOOR
  let sum = 0
  for (let i = 0; i < n; i++) sum += pcm[i] * pcm[i]
  const rms = Math.sqrt(sum / n)
  if (rms <= 0) return RMS_DB_FLOOR
  return Math.max(RMS_DB_FLOOR, 20 * Math.log10(rms / 32768))
}

export type VadState = 'idle' | 'started' | 'speaking' | 'ended'

export interface VadGateOptions {
  /** 响/静判定阈值（dBFS；出厂 params.asr.vad_threshold_db = -40） */
  thresholdDb: number
  /** 连续静音达此毫秒产 'ended'（出厂 1000） */
  silenceMs: number
  /** 累计响达此毫秒才产 'started'（抖动过滤，出厂 200） */
  minSpeechMs: number
  /** 单帧时长毫秒（512 样本 @16k = 32） */
  frameMs: number
}

export class VadGate {
  private readonly opts: VadGateOptions
  private speaking = false
  private speechMs = 0
  private silenceMs = 0

  constructor(opts: VadGateOptions) {
    this.opts = { ...opts }
  }

  /** 推一帧；biasDb = 本帧阈值抬高量（在播期回声缓解，useVoiceSession 传 PLAYBACK_BIAS_DB） */
  push(pcm: Int16Array, biasDb = 0): VadState {
    const loud = frameRmsDb(pcm) > this.opts.thresholdDb + biasDb
    const step = this.opts.frameMs
    if (!this.speaking) {
      if (!loud) {
        this.speechMs = 0
        return 'idle'
      }
      this.speechMs += step
      if (this.speechMs < this.opts.minSpeechMs) return 'idle'
      this.speaking = true
      this.silenceMs = 0
      return 'started'
    }
    if (loud) {
      this.silenceMs = 0
      return 'speaking'
    }
    this.silenceMs += step
    if (this.silenceMs < this.opts.silenceMs) return 'speaking'
    this.reset()
    return 'ended'
  }

  reset(): void {
    this.speaking = false
    this.speechMs = 0
    this.silenceMs = 0
  }
}
