/**
 * useVoiceSession ——实时语音会话（上行 WS + 采集帧封包 + 手动停止 / 60s 满收尾）。
 *
 * 单时间线：上行是全局唯一入口 /stream/audio，不生成、不保存、不提交会话身份；两台
 * 设备同时说话时后到的另一条上行由服务端以 1008 拒绝。
 *
 * 动线：start → 开上行 WS（/stream/audio，opts.discardOnAsrFailure 开启时附 on_asr_failure=discard）
 * 并等 open → useAudioCapture 启动（worklet 主路 / script 降级）→ 每帧封包发送。
 * stop（默认旧模式）→ 先停采集 → 发 end → close → onFinal；discardOnAsrFailure 开启时 stop →
 * 停采集发 end 后进入 'transcribing' 等服务端主动关闭：正常关闭才 onFinal，识别失败/空结果
 * 收到 speech_notice / 关闭 reason 短码后走 onError({phase:'asr'})，绝不进无回复的思考态。
 * start 失败与开局被拒（1013/1008/1003/1009/握手失败经 HTTP 探活分辨令牌与断网）通过
 * onError({phase:'start'}) 给出具体原因；调用方只对 voice_ws_unreachable 考虑回落 /audio。
 *
 * partial 回显走下行 WS（asr_partial 帧 → stores/voice.asrPartial）；discard 模式服务端会把
 * 本段失败原因 speech_notice 直接发在本上行连接（客户端缓存后在 onServerClose 统一回调一次）。
 * start 返回 false = 本次未进入可用录音态（具体原因已通过 onError 报告）。
 *
 * `vad`（出厂 'client'）：每帧过 VadGate——
 * - client：'ended'（连续静音 vad_silence_ms）→ stop()（与手动停止同一终止面）；
 * - provider：服务端/上游断句优先，前端只在静音 vad_silence_ms × 3 时兜底 stop()；
 * - off：零自动行为（逐字节等价基线）；
 * client/provider 下 'started' 且 stores/voice 队列在播 → interruptPlayback(在播 speechId) +
 * 上行 {"type":"interrupt","speech_id"}（不发 end，继续采集）；在播期阈值抬高 PLAYBACK_BIAS_DB
 * （回声缓解，叠加采集约束 echoCancellation）。手动停止按钮保留为兜底。
 */
import { ref } from 'vue'
import { currentApiBase, toWsUrl } from '../api/client'
import { readStoredApiToken } from '../api/base'
import { useAudioCapture, type AudioCapture } from './useAudioCapture'
import { VadGate, type VadState } from '../audio/vad'
import {
  ASR_DISCARD_CODES,
  classifyMicFailure,
  closeReasonText,
  discardFallbackText,
  probeVoiceHttpFailure,
} from '../audio/voiceErrors'
import { currentSpeechId, interruptPlayback, isPlaying } from '../stores/voice'
import { registerProfileResetHandler } from '../stores/profileActivity'

export type VoiceSessionState = 'idle' | 'connecting' | 'recording' | 'transcribing'
/** 收尾来源：manual = 用户停止/卸载；vad / timeout = 前端自动收尾（服务端据此
 *  区分「用户显式提交」与「自动轮转」，自动收尾的空转写不落账） */
export type VoiceSessionStopReason = 'manual' | 'vad' | 'timeout'
/** VAD 模式（speech.yaml params.asr.vad 同三值；出厂 client） */
export type VadMode = 'client' | 'provider' | 'off'

export interface VoiceSessionFailure {
  code: string
  message: string
  /** start = 启动未成功或开局即被服务端拒绝；asr = 录完一段后被服务端识别丢弃（不会触发 onFinal） */
  phase: 'start' | 'asr'
}

export interface VadParamsInput {
  thresholdDb?: number
  silenceMs?: number
  minSpeechMs?: number
}

export interface VoiceSessionOptions {
  onPartial?: (text: string) => void
  onFinal?: () => void
  /** 失败原因回调（可选）：有它时 start() 失败与录音失败不再只表现为静默 false/idle */
  onError?: (info: VoiceSessionFailure) => void
  /** 显式开启 on_asr_failure=discard：识别失败不存废录音、不塞 (语音)，直接收原因（默认 false） */
  discardOnAsrFailure?: boolean
  /**VAD 模式（缺省 'client'） */
  vad?: VadMode
  /**VAD 判定开口（'started'）回调——在播与否都触发 */
  onSpeechStarted?: () => void
  /** 连续对话模式（仅 vad='client' 时启用本地门控）：未检测到开口前不建上行、不发静音帧；
   *  开口后带预滚缓冲建上行，静音收尾与 60s 上限只作用于已开口段。缺省 false = 原行为逐字不变。 */
  continuous?: boolean
  /** VAD 阈值参数（缺省回退出厂镜像常量；服务端 params.asr 视图由调用方注入） */
  vadParams?: VadParamsInput
}

/** 采集目标采样率（服务端白名单 16000/48000） */
const TARGET_SAMPLE_RATE = 16000
const ALLOWED_RATES = [16000, 48000]
/** 上行帧头：4 字节 magic + 4 字节 LE 采样率 */
const MAGIC = [0x4d, 0x41, 0x41, 0x53] // "MAAS"
const HEADER_BYTES = 8
/** 单次录音上限（服务端 60s 自动 end 的前置对齐） */
const MAX_DURATION_MS = 60000
/** discard 模式等待服务端转写并关闭的兜底上限（服务端流式 15s + 整段 60s 护栏之外再留余量） */
const DISCARD_WAIT_FINAL_TIMEOUT_MS = 80_000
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
/** 连续模式开口前预滚保留毫秒：防止把第一个音节的开头吞掉 */
const PRE_ROLL_MS = 300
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

function waitOpen(ws: WebSocket, timeoutMs: number): Promise<{ ok: boolean; closeCode?: number }> {
  if (ws.readyState === WebSocket.OPEN) return Promise.resolve({ ok: true })
  return new Promise((resolve) => {
    const done = (ok: boolean, closeCode?: number): void => {
      clearTimeout(timer)
      ws.removeEventListener('open', onOpen)
      ws.removeEventListener('error', onErrorEv)
      ws.removeEventListener('close', onCloseEv)
      resolve(closeCode === undefined ? { ok } : { ok, closeCode })
    }
    const onOpen = (): void => done(true)
    const onErrorEv = (): void => done(false)
    const onCloseEv = (ev: Event): void => {
      const raw = (ev as CloseEvent)?.code
      done(false, typeof raw === 'number' ? raw : undefined)
    }
    const timer = setTimeout(() => done(false), timeoutMs)
    ws.addEventListener('open', onOpen)
    ws.addEventListener('error', onErrorEv)
    ws.addEventListener('close', onCloseEv)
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
  /** 连续模式且客户端 VAD：未开口不建上行 */
  const gated = opts.continuous === true && vadMode === 'client'
  /** 本次识别的 VAD 门（首帧按实际帧长建；off 恒 null） */
  let gate: VadGate | null = null
  /** 连续门控：开口前预滚环形缓冲、当前语音段状态 */
  let preRoll: Int16Array[] = []
  let segActive = false
  let segPending: Int16Array[] = []
  let segEnding = false
  let segEndSent = false
  let segEndReason: 'manual' | 'auto' = 'auto'
  /** 本段收音内失败只回调一次 onError；cancelledLocally 屏蔽手动 stop 收尾触发的关闭 */
  let errorNotified = false
  let cancelledLocally = false
  let waitingFinal = false
  let lastServerFailure: { code: string; message: string } | null = null

  function reportError(code: string, message: string, phase: 'start' | 'asr'): void {
    if (errorNotified || cancelledLocally || disposed) return
    errorNotified = true
    opts.onError?.({ code, message, phase })
  }

  function ensureGate(pcm: Int16Array): VadGate | null {
    if (vadMode === 'off' || !pcm.length) return null
    if (!gate) {
      const factor = vadMode === 'provider' ? VAD_PROVIDER_FALLBACK_FACTOR : 1
      gate = new VadGate({
        thresholdDb: opts.vadParams?.thresholdDb ?? VAD_THRESHOLD_DB,
        silenceMs: (opts.vadParams?.silenceMs ?? VAD_SILENCE_MS) * factor,
        minSpeechMs: opts.vadParams?.minSpeechMs ?? VAD_MIN_SPEECH_MS,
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

  function resetSegment(): void {
    preRoll = []
    segActive = false
    segPending = []
    segEnding = false
    segEndSent = false
  }

  function preRollLimit(frameLen: number): number {
    const frameMs = (frameLen * 1000) / (capture?.sampleRate.value || rate)
    return Math.max(1, Math.ceil(PRE_ROLL_MS / Math.max(1, frameMs)))
  }

  function armFinalWaitTimer(): void {
    limitTimer = setTimeout(() => {
      if (!waitingFinal) return
      waitingFinal = false
      const current = ws
      detach(current)
      ws = null
      state.value = 'idle'
      reportError('asr_timeout', '等待服务端识别结果超时，请检查网络后重试。', 'asr')
    }, DISCARD_WAIT_FINAL_TIMEOUT_MS)
  }

  function flushSegment(): void {
    const socket = ws
    if (!socket || socket.readyState !== WebSocket.OPEN || !segActive) return
    const batch = segPending
    segPending = []
    for (const frame of batch) {
      try {
        socket.send(packUplinkFrame(frame, rate))
        sentSamples += frame.length
      } catch {
        return
      }
    }
    if (segEnding && !segEndSent) {
      segEndSent = true
      try {
        socket.send(JSON.stringify({ type: 'end', reason: segEndReason }))
        state.value = 'transcribing'
        waitingFinal = true
      } catch {
        /* 发送失败由 close 事件收尾 */
      }
    }
  }

  async function openSegmentSocket(run: number): Promise<void> {
    let uplinkUrl: string
    try {
      uplinkUrl = buildUplinkUrl()
    } catch {
      uplinkUrl = ''
    }
    if (!uplinkUrl) {
      if (!disposed && !cancelledLocally && run === lifecycleEpoch) {
        state.value = 'idle'
        resetSegment()
        const cap = capture
        capture = null
        void cap?.stop()
        reportError('server_unreachable', '尚未配置服务器地址，请先在「设置 → 连接」里配置后端地址。', 'start')
      }
      return
    }
    let socket: WebSocket
    try {
      socket = new WebSocket(uplinkUrl)
    } catch {
      if (state.value !== 'idle' && !cancelledLocally && run === lifecycleEpoch) {
        state.value = 'idle'
        resetSegment()
        const cap = capture
        capture = null
        void cap?.stop()
        reportError('voice_ws_unreachable', '实时语音连接未能创建，请检查服务器地址。', 'start')
      }
      return
    }
    ws = socket
    try {
      socket.binaryType = 'arraybuffer'
    } catch {
      /* 替身容忍 */
    }
    const opened = await waitOpen(socket, OPEN_TIMEOUT_MS)
    const isCurrent = ws === socket
    if (!opened.ok || socket.readyState !== WebSocket.OPEN || disposed
      || cancelledLocally || !isCurrent || run !== lifecycleEpoch) {
      detach(socket)
      try { if (socket.readyState <= WebSocket.OPEN) socket.close(1000, 'open failed') } catch { /* 已断 */ }
      if (isCurrent) ws = null
      if (disposed || cancelledLocally || !isCurrent || run !== lifecycleEpoch) return
      if (state.value !== 'idle') {
        state.value = 'idle'
        resetSegment()
        const cap = capture
        capture = null
        void cap?.stop()
        if (opened.closeCode === 4401) {
          reportError('unauthorized', '访问令牌无效或已过期：请在「设置 → 连接」里检查访问令牌。', 'start')
        } else {
          const probed = await probeVoiceHttpFailure()
          if (!disposed && !cancelledLocally && run === lifecycleEpoch) {
            reportError(probed.code, probed.message, 'start')
          }
        }
      }
      return
    }
    socket.addEventListener('close', onServerClose)
    socket.addEventListener('message', onUplinkMessage)
    flushSegment()
  }

  function sendGatedFrame(pcm: Int16Array): void {
    if (state.value !== 'recording' || segEnding) return
    const g = ensureGate(pcm)
    const verdict: VadState | undefined = g?.push(pcm, isPlaying() ? PLAYBACK_BIAS_DB : 0)
    if (verdict === 'started') onVadStarted()
    if (!segActive) {
      if (verdict !== 'started') {
        preRoll.push(pcm)
        if (preRoll.length > preRollLimit(pcm.length)) preRoll.shift()
        return
      }
      // 检测到开口：连同预滚音频一起开始本段上行（纯沉默永远不会走到这里）
      segActive = true
      segEnding = false
      segEndSent = false
      segEndReason = 'manual'
      sentSamples = 0
      segPending = [...preRoll, pcm]
      preRoll = []
      limitTimer = setTimeout(() => void stopSegment('timeout'), MAX_DURATION_MS)
      void openSegmentSocket(lifecycleEpoch)
      return
    }
    segPending.push(pcm)
    flushSegment()
    if (verdict === 'ended') void stopSegment('vad')
  }

  async function stopSegment(reason: VoiceSessionStopReason): Promise<void> {
    if (!gated || state.value !== 'recording') return
    clearLimit()
    const cap = capture
    capture = null
    await cap?.stop()
    if (!segActive) {
      // 从未开口的纯沉默段：本地直接丢弃，不建立上行、不触发识别
      state.value = 'idle'
      resetSegment()
      gate = null
      return
    }
    segEnding = true
    segEndReason = reason === 'manual' ? 'manual' : 'auto'
    waitingFinal = true
    state.value = 'transcribing'
    armFinalWaitTimer()
    flushSegment()
  }

  function sendFrame(pcm: Int16Array): void {
    if (gated) {
      sendGatedFrame(pcm)
      return
    }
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
      const frame = JSON.parse(ev.data) as { type?: unknown; text?: unknown; code?: unknown; message?: unknown }
      if (frame.type === 'asr_partial' && typeof frame.text === 'string') opts.onPartial?.(frame.text)
      if (frame.type === 'speech_notice' && typeof frame.code === 'string' && ASR_DISCARD_CODES.has(frame.code)) {
        // discard 模式下服务端在同一上行连接先发本通知再以 1000 + reason 关闭：
        // 此处只暂存，统一在 onServerClose 收口回调一次（避免消息+关闭重复弹提示）。
        lastServerFailure = {
          code: frame.code,
          message: typeof frame.message === 'string' && frame.message ? frame.message : discardFallbackText(frame.code),
        }
      }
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
    if (state.value !== 'recording' && !waitingFinal) return
    waitingFinal = false
    resetSegment()
    detach(ws)
    ws = null
    clearLimit()
    const cap = capture
    capture = null
    state.value = 'idle'
    void cap?.stop()
    const code = typeof ev?.code === 'number' ? ev.code : 1000
    const reason = typeof ev?.reason === 'string' ? ev.reason : ''
    if (cancelledLocally) return
    if (lastServerFailure || ASR_DISCARD_CODES.has(reason)) {
      const failCode = lastServerFailure?.code || reason
      const message = lastServerFailure?.message || discardFallbackText(failCode)
      reportError(failCode, message || closeReasonText(reason, code).message, 'asr')
      return
    }
    if (NO_FINAL_CLOSE_CODES.includes(code)) {
      const info = closeReasonText(reason, code)
      reportError(info.code, info.message, 'start')
      return
    }
    if (sentEnough()) opts.onFinal?.()
  }

  async function abortStart(): Promise<false> {
    waitingFinal = false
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
    cancelledLocally = true
    waitingFinal = false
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
    resetSegment()
    state.value = 'idle'
  }

  const unregisterProfileReset = registerProfileResetHandler(abortForProfileSwitch)

  function buildUplinkUrl(): string {
    const baseWs = toWsUrl(currentApiBase(), 'stream/audio')
    const u = new URL(baseWs)
    const token = readStoredApiToken()
    if (token) u.searchParams.set('token', token)
    if (opts.discardOnAsrFailure) u.searchParams.set('on_asr_failure', 'discard')
    return token || opts.discardOnAsrFailure ? u.href : baseWs
  }

  /** 连续模式本地监听：只开麦克风跑本地 VAD，未开口不建上行连接 */
  async function startGated(): Promise<boolean> {
    const run = ++lifecycleEpoch
    state.value = 'recording'
    resetSegment()
    sentSamples = 0
    const cap = useAudioCapture({ sampleRate: TARGET_SAMPLE_RATE, onFrame: sendFrame })
    capture = cap
    try {
      await cap.start()
    } catch (e) {
      console.debug('[voice-session] 采集启动失败', e)
      const mic = classifyMicFailure(e)
      reportError(mic.code, mic.message, 'start')
      return abortStart()
    }
    rate = cap.sampleRate.value
    if (!ALLOWED_RATES.includes(rate) || disposed || capture !== cap
      || run !== lifecycleEpoch || state.value !== 'recording') {
      if (!ALLOWED_RATES.includes(rate) && !cancelledLocally && !disposed) {
        reportError('mic_failed', '麦克风采集采样率不受支持，无法启动语音。', 'start')
      }
      return abortStart()
    }
    return true
  }

  /** 开始一次实时识别；false = 流式不可用（调用方回落整段路径） */
  async function start(): Promise<boolean> {
    if (disposed || state.value !== 'idle') return false
    errorNotified = false
    cancelledLocally = false
    lastServerFailure = null
    if (gated) return startGated()
    const run = ++lifecycleEpoch
    state.value = 'connecting'
    sentSamples = 0
    gate = null
    if (disposed || run !== lifecycleEpoch) return abortStart()
    // apiToken 非空 → 上行握手 URL 追加 ?token=；discardOnAsrFailure 开启时追加
    // on_asr_failure=discard（URLSearchParams 编码，禁裸字符串拼接）。
    let uplinkUrl: string
    try {
      uplinkUrl = buildUplinkUrl()
    } catch {
      // 未配置档案 = 声明式离线，不隐式回落同源。
      reportError('server_unreachable', '尚未配置服务器地址，请先在「设置 → 连接」里配置后端地址。', 'start')
      return abortStart()
    }
    const socket = new WebSocket(uplinkUrl)
    ws = socket
    try {
      socket.binaryType = 'arraybuffer'
    } catch {
      /* 替身环境容忍 */
    }
    const opened = await waitOpen(socket, OPEN_TIMEOUT_MS)
    if (!opened.ok || socket.readyState !== WebSocket.OPEN || disposed || ws !== socket || run !== lifecycleEpoch) {
      if (!disposed && !cancelledLocally && run === lifecycleEpoch) {
        if (opened.closeCode === 4401) {
          reportError('unauthorized', '访问令牌无效或已过期：请在「设置 → 连接」里检查访问令牌。', 'start')
        } else if (opened.ok && socket.readyState !== WebSocket.OPEN) {
          // 监听器挂上之前连接已被关闭（背靠背事件）：按已关闭处理，绝不带着死连接返回 true
          reportError('voice_ws_unreachable', '实时语音连接刚建立即被关闭，请检查服务端语音服务状态后重试。', 'start')
        } else {
          // accept 前被拒（如 4401）在浏览器只暴露 1006：补一次 HTTP 探活分清令牌与网络
          const probed = await probeVoiceHttpFailure()
          if (!disposed && !cancelledLocally && run === lifecycleEpoch) {
            reportError(probed.code, probed.message, 'start')
          }
        }
      }
      return abortStart()
    }
    socket.addEventListener('close', onServerClose)
    socket.addEventListener('message', onUplinkMessage)
    const cap = useAudioCapture({ sampleRate: TARGET_SAMPLE_RATE, onFrame: sendFrame })
    capture = cap
    state.value = 'recording' // 先置位：采集首帧即可发送（open 已确认）
    try {
      await cap.start()
    } catch (e) {
      console.debug('[voice-session] 采集启动失败', e)
      const mic = classifyMicFailure(e)
      reportError(mic.code, mic.message, 'start')
      return abortStart()
    }
    rate = cap.sampleRate.value
    if (!ALLOWED_RATES.includes(rate) || disposed || capture !== cap
      || run !== lifecycleEpoch || socket.readyState !== WebSocket.OPEN) {
      if (!ALLOWED_RATES.includes(rate) && !cancelledLocally) {
        reportError('mic_failed', '麦克风采集采样率不受支持，无法启动语音。', 'start')
      } else if (!errorNotified && !cancelledLocally && !disposed && socket.readyState !== WebSocket.OPEN) {
        reportError('voice_ws_unreachable', '语音连接在启动麦克风期间被关闭，未能开始收音。', 'start')
      }
      return abortStart()
    }
    limitTimer = setTimeout(() => void stop('timeout'), MAX_DURATION_MS)
    return true
  }

  /** 停止：停采集。默认（legacy）立即发 end 并本地关 WS、触发 onFinal；
   *  discardOnAsrFailure 开启时发 end 后保持连接由服务端主动关闭（transcribing 态）：
   *  识别成功服务端落账后正常关闭 → onFinal；识别失败/空结果服务端发原因丢弃并关闭 →
   *  onError（不触发 onFinal，不进入无回复的思考态）。 */
  async function stop(reason: VoiceSessionStopReason = 'manual'): Promise<void> {
    if (gated) {
      await stopSegment(reason)
      return
    }
    if (state.value !== 'recording') return
    clearLimit()
    const cap = capture
    capture = null
    await cap?.stop()
    const socket = ws
    if (opts.discardOnAsrFailure && !cancelledLocally && !disposed) {
      state.value = 'transcribing'
      if (socket && socket.readyState === WebSocket.OPEN) {
        try {
          socket.send(JSON.stringify({ type: 'end', reason: reason === 'manual' ? 'manual' : 'auto' }))
          waitingFinal = true
          limitTimer = setTimeout(() => {
            if (!waitingFinal) return
            waitingFinal = false
            const current = ws
            detach(current)
            ws = null
            try { current?.close(1000, 'end wait timeout') } catch { /* 已断 */ }
            state.value = 'idle'
            reportError('asr_timeout', '等待服务端识别结果超时，请检查网络后重试。', 'asr')
          }, DISCARD_WAIT_FINAL_TIMEOUT_MS)
          return
        } catch {
          /* 发送失败按断连收尾 */
        }
      }
      waitingFinal = false
      detach(socket)
      ws = null
      state.value = 'idle'
      reportError('server_unreachable', '语音连接已断开，未能完成本次识别，请重试。', 'asr')
      return
    }
    cancelledLocally = true
    state.value = 'idle'
    detach(socket)
    ws = null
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

  /** 取消本次录音并丢弃未收尾音频：发 cancel 帧后关闭（服务端丢弃不触发 AI），绝不回调 onFinal/onError。
   *  用于用户主动结束连续会话、窗口隐藏闭麦暂停、客户端退出/卸载。 */
  async function cancel(): Promise<void> {
    cancelledLocally = true
    waitingFinal = false
    clearLimit()
    resetSegment()
    gate = null
    lifecycleEpoch += 1
    state.value = 'idle'
    const cap = capture
    capture = null
    const socket = ws
    detach(socket)
    ws = null
    if (socket && socket.readyState <= WebSocket.OPEN) {
      try {
        if (socket.readyState === WebSocket.OPEN) {
          socket.send(JSON.stringify({ type: 'cancel' }))
        }
        socket.close(1000, 'cancel')
      } catch {
        /* 已断 */
      }
    }
    await cap?.stop()
  }

  /** 卸载：连续模式取消丢弃未收尾段；默认模式沿用录音中按 stop 收尾（服务端断连亦视同 end） */
  function dispose(): void {
    if (gated) {
      void cancel()
      disposed = true
      unregisterProfileReset()
      return
    }
    disposed = true // 建连中：start 续延见 disposed 即放弃
    cancelledLocally = true
    if (state.value === 'recording') {
      void stop()
      return
    }
    waitingFinal = false
    clearLimit()
    detach(ws)
    const socket = ws
    ws = null
    state.value = 'idle'
    try { socket?.close(1000, 'dispose') } catch { /* 已关闭 */ }
    lifecycleEpoch += 1
    unregisterProfileReset()
  }

  return { start, stop, cancel, dispose, state }
}

export type VoiceSession = ReturnType<typeof useVoiceSession>
