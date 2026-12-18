/**
 * useVoiceSession ——实时语音会话（上行 WS + 采集帧封包 + 手动停止 / 60s 满收尾）。
 *
 * 动线：start → 无会话先建会话（opts.ensureSession，缺席则 createSession 并回填
 * sessionId）→ 开上行 WS（toWsUrl 同构 /stream/{sid}/audio）并等 open → useAudioCapture
 * 启动（worklet 主路 / script 降级）→ 每帧封包 b"MAAS" + u32le 采样率 + Int16 LE 发送。
 * stop → 先停采集 → 发 {"type":"end","reason":"manual"|"auto"} → close → onFinal 恰一次；
 * 服务端随后落 final（reason=auto 且转写为空 = 丢弃本轮，不产 user message）。
 * user message、回复走既有下行 chunk 流。服务端主动关闭（满 60s / 违规）同样收尾一次。
 * onFinal 只在「会产出 final」的收尾触发：已发帧累计 ≥ MIN_AUDIO_MS，且
 * end 正常发出 / 服务端以非失败码关闭（1003/1008/1009/1013 = 零事件，不触发）。
 *
 * partial 回显走下行 WS（asr_partial 帧 → stores/voice.asrPartial），上行通道不承载回显；
 * onPartial 仅在上行若收到 asr_partial 文本帧时转调（前向兼容面）。
 * start 返回 false = 流式不可用（建会话失败 / 上行未 open / 采集失败 / 采样率不在白名单），
 * 调用方回落整段 /audio 路径（useVoiceInput）。不提供「取消」：上行断连在服务端视同 end，
 * 丢弃语义不在本实现契约内。
 *
 * `vad`（出厂 'client'）：每帧过 VadGate——
 * - client：'ended'（连续静音 vad_silence_ms）→ stop()（与手动停止同一终止面）；
 * - provider：服务端/上游断句优先，前端只在静音 vad_silence_ms × 3 时兜底 stop()；
 * - off：零自动行为（逐字节等价基线）；
 * client/provider 下 'started' 且 stores/voice 队列在播 → interruptPlayback(在播 speechId) +
 * 上行 {"type":"interrupt","speech_id"}（不发 end，继续采集）；在播期阈值抬高 PLAYBACK_BIAS_DB
 * （回声缓解，叠加采集约束 echoCancellation）。手动停止按钮保留为兜底。
 */
import { ref, type Ref } from 'vue'
import { createSession, currentApiBase, toWsUrl } from '../api/client'
import { readStoredApiToken } from '../api/base'
import { useAudioCapture, type AudioCapture } from './useAudioCapture'
import { VadGate, type VadState } from '../audio/vad'
import { currentSpeechId, interruptPlayback, isPlaying } from '../stores/voice'
import { registerProfileResetHandler } from '../stores/profileActivity'

export type VoiceSessionState = 'idle' | 'connecting' | 'recording'
/** 收尾来源：manual = 用户停止/卸载；vad / timeout = 前端自动收尾（服务端据此
 *  区分「用户显式提交」与「自动轮转」，自动收尾的空转写不落账） */
export type VoiceSessionStopReason = 'manual' | 'vad' | 'timeout'
/** VAD 模式（speech.yaml params.asr.vad 同三值；出厂 client） */
export type VadMode = 'client' | 'provider' | 'off'

export interface VoiceSessionOptions {
  sessionId: Ref<string | null> | Ref<string>
  onPartial?: (text: string) => void
  onFinal?: () => void
  /** 无会话时建会话并返回 id（ChatView 传 ensureSession：同时订阅下行 WS）；抛错 = 失败 */
  ensureSession?: () => Promise<string>
  /**VAD 模式（缺省 'client'） */
  vad?: VadMode
  /**VAD 判定开口（'started'）回调——在播与否都触发 */
  onSpeechStarted?: () => void
}

/** 采集目标采样率（服务端白名单 16000/48000） */
const TARGET_SAMPLE_RATE = 16000
const ALLOWED_RATES = [16000, 48000]
/** 上行帧头：4 字节 magic + 4 字节 LE 采样率 */
const MAGIC = [0x4d, 0x41, 0x41, 0x53] // "MAAS"
const HEADER_BYTES = 8
/** 单次录音上限（服务端 60s 自动 end 的前置对齐） */
const MAX_DURATION_MS = 60000
/** 上行 open 等待上限 */
const OPEN_TIMEOUT_MS = 5000
/** 服务端 params.asr.min_audio_ms 出厂值镜像：不足即丢弃（零事件），不触发 onFinal */
const MIN_AUDIO_MS = 100
/** 服务端「放弃本次、零事件」关闭码：帧违规 / 并发 / 超帧长 / 未装配 */
const NO_FINAL_CLOSE_CODES = [1003, 1008, 1009, 1013]
/** VAD 门限：params.asr.vad_threshold_db / vad_silence_ms / vad_min_speech_ms 出厂值镜像 */
const VAD_THRESHOLD_DB = -40
const VAD_SILENCE_MS = 1000
const VAD_MIN_SPEECH_MS = 200
/** provider 模式兜底：静音达 vad_silence_ms × 此倍数仍未被上游断句 → 前端 end */
const VAD_PROVIDER_FALLBACK_FACTOR = 3
/** 在播期阈值抬高量（回声缓解；vad_playback_bias_db，常量非配置） */
const PLAYBACK_BIAS_DB = 6

/** Int16 帧 → 上行二进制帧（ArrayBuffer） */
export function packUplinkFrame(pcm: Int16Array, sampleRate: number): ArrayBuffer {
  const buf = new ArrayBuffer(HEADER_BYTES + pcm.length * 2)
  const u8 = new Uint8Array(buf)
  u8.set(MAGIC, 0)
  const view = new DataView(buf)
  view.setUint32(4, sampleRate, true)
  for (let k = 0; k < pcm.length; k++) view.setInt16(HEADER_BYTES + k * 2, pcm[k], true)
  return buf
}

function waitOpen(ws: WebSocket, timeoutMs: number): Promise<boolean> {
  if (ws.readyState === WebSocket.OPEN) return Promise.resolve(true)
  return new Promise((resolve) => {
    const done = (ok: boolean): void => {
      clearTimeout(timer)
      ws.removeEventListener('open', onOpen)
      ws.removeEventListener('error', onFail)
      ws.removeEventListener('close', onFail)
      resolve(ok)
    }
    const onOpen = (): void => done(true)
    const onFail = (): void => done(false)
    const timer = setTimeout(() => done(false), timeoutMs)
    ws.addEventListener('open', onOpen)
    ws.addEventListener('error', onFail)
    ws.addEventListener('close', onFail)
  })
}

export function useVoiceSession(opts: VoiceSessionOptions) {
  const state = ref<VoiceSessionState>('idle')
  let ws: WebSocket | null = null
  let capture: AudioCapture | null = null
  let rate = TARGET_SAMPLE_RATE
  let limitTimer: ReturnType<typeof setTimeout> | null = null
  let disposed = false
  /** 生命周期代次：档案切换/卸载递增，作废在途 start 续延。 */
  let lifecycleEpoch = 0
  /** 本次已发出的采样数（判定是否达 MIN_AUDIO_MS） */
  let sentSamples = 0
  const vadMode: VadMode = opts.vad ?? 'client'
  /** 本次识别的 VAD 门（首帧按实际帧长建；off 恒 null） */
  let gate: VadGate | null = null

  function ensureGate(pcm: Int16Array): VadGate | null {
    if (vadMode === 'off' || !pcm.length) return null
    if (!gate) {
      const factor = vadMode === 'provider' ? VAD_PROVIDER_FALLBACK_FACTOR : 1
      gate = new VadGate({
        thresholdDb: VAD_THRESHOLD_DB,
        silenceMs: VAD_SILENCE_MS * factor,
        minSpeechMs: VAD_MIN_SPEECH_MS,
        frameMs: (pcm.length * 1000) / (capture?.sampleRate.value || rate),
      })
    }
    return gate
  }

  /** 开口：在播 → 本地清场 + 上行 interrupt（打断不是回合结束：不发 end，继续采集） */
  function onVadStarted(): void {
    opts.onSpeechStarted?.()
    if (!isPlaying()) return
    const speechId = currentSpeechId()
    interruptPlayback(speechId)
    const socket = ws
    if (!speechId || !socket || socket.readyState !== WebSocket.OPEN) return
    try {
      socket.send(JSON.stringify({ type: 'interrupt', speech_id: speechId }))
    } catch {
      /* 连接已断：本地清场已生效 */
    }
  }

  function runVad(pcm: Int16Array): void {
    const g = ensureGate(pcm)
    if (!g) return
    const verdict: VadState = g.push(pcm, isPlaying() ? PLAYBACK_BIAS_DB : 0)
    if (verdict === 'started') onVadStarted()
    else if (verdict === 'ended') void stop('vad') // 单一终止面（自动收尾）
  }

  function sentEnough(): boolean {
    return (sentSamples * 1000) / rate >= MIN_AUDIO_MS
  }

  function sendFrame(pcm: Int16Array): void {
    const socket = ws
    if (!socket || socket.readyState !== WebSocket.OPEN || state.value !== 'recording') return
    try {
      socket.send(packUplinkFrame(pcm, rate))
      sentSamples += pcm.length
    } catch {
      /* 连接已断：服务端视同 end，close 监听收尾 */
      return
    }
    runVad(pcm)
  }

  function onUplinkMessage(ev: MessageEvent): void {
    if (typeof ev.data !== 'string') return
    try {
      const frame = JSON.parse(ev.data) as { type?: unknown; text?: unknown }
      if (frame.type === 'asr_partial' && typeof frame.text === 'string') opts.onPartial?.(frame.text)
    } catch {
      /* 非 JSON 忽略 */
    }
  }

  function detach(socket: WebSocket | null): void {
    if (!socket) return
    socket.removeEventListener('close', onServerClose)
    socket.removeEventListener('message', onUplinkMessage)
  }

  function clearLimit(): void {
    if (limitTimer !== null) {
      clearTimeout(limitTimer)
      limitTimer = null
    }
  }

  /** 服务端主动关闭（满 60s 自动 end / 违规帧 / 未装配）：停采集，收尾一次；
   *  失败码关闭或帧量不足 = 无 final，不触发 onFinal */
  function onServerClose(ev?: CloseEvent): void {
    if (state.value !== 'recording') return
    detach(ws)
    ws = null
    clearLimit()
    const cap = capture
    capture = null
    state.value = 'idle'
    void cap?.stop()
    const code = typeof ev?.code === 'number' ? ev.code : 1000
    if (!NO_FINAL_CLOSE_CODES.includes(code) && sentEnough()) opts.onFinal?.()
  }

  async function abortStart(): Promise<false> {
    const socket = ws
    ws = null
    detach(socket)
    if (socket && socket.readyState <= WebSocket.OPEN) {
      try {
        socket.close(1000, 'start aborted')
      } catch {
        /* 关闭失败静默 */
      }
    }
    const cap = capture
    capture = null
    await cap?.stop()
    state.value = 'idle'
    return false
  }

  /** 切换连接档案 → 取消上行 WS/采集/在途建连，且不触发 onFinal。
   *  实例保持可用（disposed 不变），新档案可重新 start。 */
  function abortForProfileSwitch(): void {
    lifecycleEpoch += 1
    clearLimit()
    const socket = ws
    ws = null
    detach(socket)
    if (socket && socket.readyState <= WebSocket.OPEN) {
      try {
        socket.close(1000, 'profile switch')
      } catch {
        /* 关闭失败静默 */
      }
    }
    const cap = capture
    capture = null
    if (cap) void cap.stop()
    sentSamples = 0
    gate = null
    state.value = 'idle'
  }

  const unregisterProfileReset = registerProfileResetHandler(abortForProfileSwitch)

  /** 开始一次实时识别；false = 流式不可用（调用方回落整段路径） */
  async function start(): Promise<boolean> {
    if (disposed || state.value !== 'idle') return false
    const run = ++lifecycleEpoch
    state.value = 'connecting'
    sentSamples = 0
    gate = null
    let sid = opts.sessionId.value || ''
    if (!sid) {
      try {
        if (opts.ensureSession) {
          sid = await opts.ensureSession()
        } else {
          sid = await createSession()
          ;(opts.sessionId as Ref<string | null>).value = sid
        }
      } catch {
        sid = '' // 建会话失败：流式不可用，调用方回落整段路径（上传时会再提示失败原因）
      }
    }
    if (!sid || disposed || run !== lifecycleEpoch) return abortStart()
    // apiToken 非空 → 上行握手 URL 追加 ?token=（与下行 stream.ts
    // 同款 URLSearchParams 编码——禁字符串拼接）；token 空 → URL 逐字节不动。
    // 后端 _ws_auth 对 /stream/{sid}/audio deny-before-accept，缺 token 即 4401。
    let uplinkUrl: string
    try {
      uplinkUrl = toWsUrl(currentApiBase(), `stream/${encodeURIComponent(sid)}/audio`)
    } catch {
      // 未配置档案 = 声明式离线，不隐式回落同源。
      return abortStart()
    }
    const token = readStoredApiToken()
    if (token) {
      const wsUrl = new URL(uplinkUrl)
      wsUrl.searchParams.set('token', token)
      uplinkUrl = wsUrl.href
    }
    const socket = new WebSocket(uplinkUrl)
    ws = socket
    try {
      socket.binaryType = 'arraybuffer'
    } catch {
      /* 替身环境容忍 */
    }
    if (!(await waitOpen(socket, OPEN_TIMEOUT_MS)) || disposed || ws !== socket
      || run !== lifecycleEpoch) return abortStart()
    socket.addEventListener('close', onServerClose)
    socket.addEventListener('message', onUplinkMessage)
    const cap = useAudioCapture({ sampleRate: TARGET_SAMPLE_RATE, onFrame: sendFrame })
    capture = cap
    state.value = 'recording' // 先置位：采集首帧即可发送（open 已确认）
    try {
      await cap.start()
    } catch (e) {
      console.debug('[voice-session] 采集启动失败，回落整段路径', e)
      return abortStart()
    }
    rate = cap.sampleRate.value
    if (!ALLOWED_RATES.includes(rate) || disposed || capture !== cap
      || run !== lifecycleEpoch) return abortStart()
    limitTimer = setTimeout(() => void stop('timeout'), MAX_DURATION_MS)
    return true
  }

  /** 停止：停采集 → end → close → onFinal 至多一次（end 已发且帧量达标才触发）。
   *  reason 随 end 帧上行：服务端据此区分显式提交与他人不可见的自动收尾。 */
  async function stop(reason: VoiceSessionStopReason = 'manual'): Promise<void> {
    if (state.value !== 'recording') return
    state.value = 'idle'
    clearLimit()
    const cap = capture
    capture = null
    await cap?.stop()
    const socket = ws
    ws = null
    detach(socket)
    let ended = false
    if (socket && socket.readyState === WebSocket.OPEN) {
      try {
        socket.send(JSON.stringify({ type: 'end', reason: reason === 'manual' ? 'manual' : 'auto' }))
        ended = true
      } catch {
        /* 已断：服务端视同 end */
      }
      try {
        socket.close(1000, 'end')
      } catch {
        /* 关闭失败静默 */
      }
    }
    if (ended && sentEnough()) opts.onFinal?.()
  }

  /** 卸载：录音中即按 stop 收尾（服务端断连亦视同 end，不留半开连接） */
  function dispose(): void {
    disposed = true // 建连中：start 续延见 disposed 即放弃
    lifecycleEpoch += 1
    unregisterProfileReset()
    if (state.value === 'recording') void stop()
  }

  return { start, stop, dispose, state }
}

export type VoiceSession = ReturnType<typeof useVoiceSession>
