/** 单轮流式 ASR：上行 PCM16 WS + 客户端 VAD + 60 秒上限。
 *
 * discardOnAsrFailure=true（生产通话装配开启，对应服务端 on_asr_failure=discard）：
 * - 停止收音后保持上行连接进入 transcribing，等服务端识别完主动关闭：
 *   正常 1000 关闭 → onFinal（识别成功已落账）；关闭 reason 为丢弃短码 → 只回调 onNotice（丢弃的
 *   录音不会再有 AI 回复，绝不触发 onFinal 让通话卡在思考态）；
 * - 启动失败/被拒/采集失败都给出具体原因，不再把网络不通、令牌失效、麦克风被占用混成一句泛称。
 * 默认 false（单测或未开启方）保留原有立即关闭与回调语义逐字不变。
 */

import { ref, type Ref } from 'vue'
import { apiRequest, joinUrl } from '../api/client'
import { settings } from '../stores/settings'
import { useAudioCapture, type AudioCapture } from './capture'
import { VadGate, type VadState } from './vad'
import {
  ASR_DISCARD_CODES,
  closeFailureInfo,
  discardInfo,
  micFailureMessage,
  probeHttpConnectFailure,
} from './voiceErrors'

export type CallSessionState = 'idle' | 'connecting' | 'recording' | 'transcribing'
export type CallStopReason = 'manual' | 'vad' | 'timeout' | 'cancel'

export interface CallSessionOptions {
  onPartial?: (text: string) => void
  /** 正常收尾且音频达到最短时长：本轮将产生识别结果。 */
  onFinal?: () => void
  /** 音频过短，服务端零事件：连续通话应直接重新聆听。 */
  onIgnored?: () => void
  /** 连接失败（录音中或旧模式）；连续通话应结束，避免快速重连刷屏。 */
  onFailure?: (message: string) => void
  /** discard 模式结果通知：soft=true 表示「没听清」（可继续聆听），soft=false 表示失败/被拒；
   *  连续模式下第 3 参数附带稳定 code 供调用方区分软/硬故障（非连续模式保持 2 参数调用）。 */
  onNotice?: (message: string, soft: boolean, code?: string) => void
  /** 显式开启 on_asr_failure=discard（默认 false 保持旧语义） */
  discardOnAsrFailure?: boolean
  captureFactory?: (options: { sampleRate: number; onFrame: (pcm: Int16Array) => void }) => AudioCapture
  wsFactory?: (url: string) => WebSocket
  /** 连续通话门控：未检测到开口前不建上行、不发静音帧；60s 上限只作用于已开口语音段。 */
  continuous?: boolean
  /** 可选 VAD 参数覆盖（缺省读取 params.asr，读取失败回退出厂默认） */
  vadParams?: { thresholdDb?: number; silenceMs?: number; minSpeechMs?: number }
}

const TARGET_SAMPLE_RATE = 16000
const MAGIC = [0x4d, 0x41, 0x41, 0x53]
const HEADER_BYTES = 8
const MAX_DURATION_MS = 60000
const OPEN_TIMEOUT_MS = 5000
const MIN_AUDIO_MS = 100
/** discard 模式等待服务端识别并主动关闭的兜底上限（服务端流式 15s + 整段 60s 护栏外再留余量） */
const DISCARD_WAIT_FINAL_MS = 80_000
const NO_FINAL_CLOSE_CODES = [1003, 1008, 1009, 1013]
const VAD_THRESHOLD_DB = -40
const VAD_SILENCE_MS = 1000
const VAD_MIN_SPEECH_MS = 200
const PRE_ROLL_MS = 300

export function packUplinkFrame(pcm: Int16Array, sampleRate: number): ArrayBuffer {
  const buffer = new ArrayBuffer(HEADER_BYTES + pcm.length * 2)
  const bytes = new Uint8Array(buffer)
  bytes.set(MAGIC, 0)
  const view = new DataView(buffer)
  view.setUint32(4, sampleRate, true)
  for (let i = 0; i < pcm.length; i++) view.setInt16(HEADER_BYTES + i * 2, pcm[i], true)
  return buffer
}

function uplinkUrl(discardOnAsrFailure: boolean): string {
  const url = new URL(joinUrl(settings.serverBase, 'stream/audio'))
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  if (settings.apiToken) url.searchParams.set('token', settings.apiToken)
  if (discardOnAsrFailure) url.searchParams.set('on_asr_failure', 'discard')
  return url.href
}

function waitOpen(socket: WebSocket, timeoutMs: number): Promise<{ ok: boolean; closeCode?: number }> {
  if (socket.readyState === WebSocket.OPEN) return Promise.resolve({ ok: true })
  return new Promise((resolve) => {
    const done = (ok: boolean, closeCode?: number) => {
      clearTimeout(timer)
      socket.removeEventListener('open', onOpen)
      socket.removeEventListener('error', onFail)
      socket.removeEventListener('close', onClose)
      resolve(closeCode === undefined ? { ok } : { ok, closeCode })
    }
    const onOpen = () => done(true)
    const onFail = () => done(false)
    const onClose = (ev: Event) => {
      const raw = (ev as CloseEvent)?.code
      done(false, typeof raw === 'number' ? raw : undefined)
    }
    const timer = setTimeout(() => done(false), timeoutMs)
    socket.addEventListener('open', onOpen)
    socket.addEventListener('error', onFail)
    socket.addEventListener('close', onClose)
  })
}

export interface CallSession {
  state: Ref<CallSessionState>
  start(): Promise<boolean>
  stop(reason?: CallStopReason): Promise<void>
  dispose(): void
}

export function useCallSession(options: CallSessionOptions): CallSession {
  const state = ref<CallSessionState>('idle')
  let socket: WebSocket | null = null
  let capture: AudioCapture | null = null
  let rate = TARGET_SAMPLE_RATE
  let limitTimer: ReturnType<typeof setTimeout> | null = null
  let disposed = false
  let generation = 0
  let sentSamples = 0
  let gate: VadGate | null = null
  let finalNotified = false
  let stopCompletion: Promise<void> = Promise.resolve()
  /** 正在释放的一轮可被随后的挂断升级为 cancel。 */
  let pendingStopReason: CallStopReason | null = null
  /** 已进入建连/采集的最新启动代次；用于区分“取消”与“新一轮启动”。 */
  let latestStartRun = 0
  const gated = options.continuous === true
  /** discard 模式专用状态 */
  let outcomeReported = false
  let cancelledLocally = false
  let waitingFinal = false
  let serverNotice: { code: string; message: string } | null = null
  /** 连续门控专用状态 */
  let preRoll: Int16Array[] = []
  let segActive = false
  let segPending: Int16Array[] = []
  let segEnding = false
  let segEndSent = false
  let segEndReason: 'manual' | 'auto' = 'auto'
  let vadThresholdDb = VAD_THRESHOLD_DB
  let vadSilenceMs = VAD_SILENCE_MS
  let vadMinSpeechMs = VAD_MIN_SPEECH_MS

  function segReset(): void {
    preRoll = []
    segActive = false
    segPending = []
    segEnding = false
    segEndSent = false
  }

  function clearLimit(): void {
    if (limitTimer !== null) {
      clearTimeout(limitTimer)
      limitTimer = null
    }
  }

  function sentEnough(): boolean {
    return sentSamples * 1000 / rate >= MIN_AUDIO_MS
  }

  function notifyFinal(): void {
    if (finalNotified || outcomeReported) return
    finalNotified = true
    options.onFinal?.()
  }

  function notifyOutcome(message: string, soft: boolean, code?: string): void {
    if (outcomeReported || cancelledLocally || disposed) return
    outcomeReported = true
    if (options.onNotice) {
      if (code !== undefined) options.onNotice(message, soft, code)
      else options.onNotice(message, soft)
    } else if (soft) {
      options.onIgnored?.()
    } else {
      options.onFailure?.(message)
    }
  }

  function preRollLimit(frameLen: number): number {
    const frameMs = (frameLen * 1000) / (capture?.sampleRate.value || rate)
    return Math.max(1, Math.ceil(PRE_ROLL_MS / Math.max(1, frameMs)))
  }

  function flushSegment(): void {
    const current = socket
    if (!current || current.readyState !== WebSocket.OPEN || !segActive) return
    const batch = segPending
    segPending = []
    for (const frame of batch) {
      try {
        current.send(packUplinkFrame(frame, rate))
        sentSamples += frame.length
      } catch {
        return
      }
    }
    if (segEnding && !segEndSent) {
      segEndSent = true
      try {
        current.send(JSON.stringify({ type: 'end', reason: segEndReason }))
      } catch { /* 断连由 close 收尾 */ }
    }
  }

  function armFinalWaitTimer(): void {
    limitTimer = setTimeout(() => {
      if (!waitingFinal) return
      waitingFinal = false
      const s = socket
      socket = null
      detach(s)
      try { s?.close(1000, 'end wait timeout') } catch { /* 已断 */ }
      state.value = 'idle'
      notifyOutcome('等待服务端识别结果超时，请检查网络后再试', false, 'asr_timeout')
    }, DISCARD_WAIT_FINAL_MS)
  }

  async function openSegmentSocket(run: number): Promise<void> {
    let current: WebSocket
    try {
      const factory = options.wsFactory ?? ((url: string) => new WebSocket(url))
      current = factory(uplinkUrl(!!options.discardOnAsrFailure))
      socket = current
      current.binaryType = 'arraybuffer'
    } catch {
      handleSegmentOpenFailure({ code: 'voice_ws_unreachable', message: '无法建立语音连接，请检查服务器地址是否正确' }, run)
      return
    }
    const opened = await waitOpen(current, OPEN_TIMEOUT_MS)
    const isCurrent = socket === current
    if (!opened.ok || current.readyState !== WebSocket.OPEN || disposed
      || cancelledLocally || !isCurrent || generation !== run) {
      detach(current)
      if (current.readyState <= WebSocket.OPEN) {
        try { current.close(1000, 'open failed') } catch { /* 已关闭 */ }
      }
      if (isCurrent) socket = null
      if (disposed || cancelledLocally || !isCurrent || generation !== run) return
      if (opened.closeCode === 4401) {
        handleSegmentOpenFailure({ code: 'unauthorized', message: '访问令牌无效或已过期，请在设置里更新访问令牌' }, run)
      } else {
        const info = await probeHttpConnectFailure()
        handleSegmentOpenFailure(info, run)
      }
      return
    }
    current.addEventListener('close', onServerClose)
    current.addEventListener('message', onMessage)
    flushSegment()
  }

  function handleSegmentOpenFailure(info: { code: string; message: string }, run: number): void {
    if (disposed || cancelledLocally || generation !== run) return
    clearLimit()
    waitingFinal = false
    segReset()
    state.value = 'idle'
    const oldCapture = capture
    capture = null
    void oldCapture?.stop()
    notifyOutcome(info.message, false, info.code)
  }

  async function loadVadParams(run: number): Promise<void> {
    if (options.vadParams) {
      vadThresholdDb = options.vadParams.thresholdDb ?? VAD_THRESHOLD_DB
      vadSilenceMs = options.vadParams.silenceMs ?? VAD_SILENCE_MS
      vadMinSpeechMs = options.vadParams.minSpeechMs ?? VAD_MIN_SPEECH_MS
      return
    }
    try {
      const data = await apiRequest<unknown>('GET', 'config/speech/params', undefined, { timeoutMs: 1500 })
      if (generation !== run || disposed || state.value !== 'recording') return
      const asr = (data as { params?: { asr?: unknown } } | null)?.params?.asr
      if (!asr || typeof asr !== 'object') return
      const rec = asr as Record<string, unknown>
      if (typeof rec.vad_threshold_db === 'number' && Number.isFinite(rec.vad_threshold_db)) vadThresholdDb = rec.vad_threshold_db
      if (typeof rec.vad_silence_ms === 'number' && Number.isFinite(rec.vad_silence_ms)) vadSilenceMs = rec.vad_silence_ms
      if (typeof rec.vad_min_speech_ms === 'number' && Number.isFinite(rec.vad_min_speech_ms)) vadMinSpeechMs = rec.vad_min_speech_ms
    } catch { /* 读取失败沿用默认 */ }
  }

  function sendGatedFrame(pcm: Int16Array): void {
    if (state.value !== 'recording' || segEnding) return
    if (!gate && pcm.length) {
      gate = new VadGate({
        thresholdDb: vadThresholdDb,
        silenceMs: vadSilenceMs,
        minSpeechMs: vadMinSpeechMs,
        frameMs: pcm.length * 1000 / rate,
      })
    }
    const verdict: VadState | undefined = gate?.push(pcm)
    if (!segActive) {
      if (verdict !== 'started') {
        preRoll.push(pcm)
        if (preRoll.length > preRollLimit(pcm.length)) preRoll.shift()
        return
      }
      segActive = true
      segEnding = false
      segEndSent = false
      segEndReason = 'manual'
      sentSamples = 0
      segPending = [...preRoll, pcm]
      preRoll = []
      limitTimer = setTimeout(() => void stopGated('timeout'), MAX_DURATION_MS)
      void openSegmentSocket(generation)
      return
    }
    segPending.push(pcm)
    flushSegment()
    if (verdict === 'ended') void stopGated('vad')
  }

  async function stopGated(reason: CallStopReason): Promise<void> {
    if (reason === 'cancel') {
      cancelledLocally = true
      waitingFinal = false
      clearLimit()
      segReset()
      gate = null
      generation += 1
      state.value = 'idle'
      const oldCapture = capture
      capture = null
      const current = socket
      socket = null
      detach(current)
      if (current && current.readyState <= WebSocket.OPEN) {
        try {
          if (current.readyState === WebSocket.OPEN) current.send(JSON.stringify({ type: 'cancel' }))
          current.close(1000, 'call cancelled')
        } catch { /* 已关闭 */ }
      }
      stopCompletion = oldCapture?.stop() ?? Promise.resolve()
      return stopCompletion
    }
    if (state.value !== 'recording') return stopCompletion
    clearLimit()
    const oldCapture = capture
    capture = null
    await oldCapture?.stop()
    if (!segActive) {
      state.value = 'idle'
      segReset()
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
    const current = socket
    if (!current || current.readyState !== WebSocket.OPEN || state.value !== 'recording') return
    try {
      current.send(packUplinkFrame(pcm, rate))
      sentSamples += pcm.length
    } catch {
      return
    }
    if (!gate && pcm.length) {
      gate = new VadGate({
        thresholdDb: VAD_THRESHOLD_DB,
        silenceMs: VAD_SILENCE_MS,
        minSpeechMs: VAD_MIN_SPEECH_MS,
        frameMs: pcm.length * 1000 / rate,
      })
    }
    const verdict: VadState | undefined = gate?.push(pcm)
    if (verdict === 'ended') void stop('vad')
  }

  function onMessage(event: MessageEvent): void {
    if (typeof event.data !== 'string') return
    try {
      const frame = JSON.parse(event.data) as { type?: unknown; text?: unknown; code?: unknown; message?: unknown }
      if (frame.type === 'asr_partial' && typeof frame.text === 'string') options.onPartial?.(frame.text)
      if (
        options.discardOnAsrFailure
        && frame.type === 'speech_notice'
        && typeof frame.code === 'string'
        && ASR_DISCARD_CODES.has(frame.code)
      ) {
        // 服务端随后会主动以 1000 + reason 关闭：只暂存，统一在 onServerClose 回调一次
        serverNotice = {
          code: frame.code,
          message: typeof frame.message === 'string' && frame.message
            ? frame.message
            : discardInfo(frame.code).message,
        }
      }
    } catch { /* 非 JSON 忽略 */ }
  }

  function detach(current: WebSocket | null): void {
    if (!current) return
    current.removeEventListener('close', onServerClose)
    current.removeEventListener('message', onMessage)
  }

  function onServerClose(event: CloseEvent): void {
    if (state.value !== 'recording' && !(options.discardOnAsrFailure && state.value === 'transcribing')) return
    const wasWaiting = waitingFinal
    waitingFinal = false
    state.value = 'idle'
    clearLimit()
    segReset()
    const oldCapture = capture
    capture = null
    void oldCapture?.stop()
    if (options.discardOnAsrFailure) {
      detach(socket)
      socket = null
      if (cancelledLocally) return
      const code = typeof event.code === 'number' ? event.code : 1000
      const reason = typeof event.reason === 'string' ? event.reason : ''
      if (serverNotice || ASR_DISCARD_CODES.has(reason)) {
        const codeKey = serverNotice?.code || reason
        const info = discardInfo(codeKey, serverNotice?.message)
        notifyOutcome(info.message, codeKey === 'asr_empty', gated ? codeKey : undefined)
        return
      }
      if (NO_FINAL_CLOSE_CODES.includes(code)) {
        const info = closeFailureInfo(code, reason)
        notifyOutcome(info.message, false, gated ? info.code : undefined)
        return
      }
      if (!sentEnough()) {
        if (!wasWaiting) options.onIgnored?.()
        return
      }
      notifyFinal()
      return
    }
    const code = typeof event.code === 'number' ? event.code : 1000
    if (NO_FINAL_CLOSE_CODES.includes(code)) {
      options.onFailure?.(
        code === 1013 ? '语音转写服务未装配，请在服务端配置 ASR' : '语音连接被服务端拒绝',
      )
      return
    }
    if (!sentEnough()) {
      options.onIgnored?.()
      return
    }
    notifyFinal()
  }

  async function abortStart(ownerSocket?: WebSocket, ownerCapture?: AudioCapture | null): Promise<false> {
    waitingFinal = false
    if (ownerSocket) {
      detach(ownerSocket)
      if (ownerSocket.readyState <= WebSocket.OPEN) {
        try { ownerSocket.close(1000, 'start aborted') } catch { /* 已关闭 */ }
      }
      if (socket === ownerSocket) socket = null
    }
    const oldCapture = ownerCapture ?? capture
    if (!ownerCapture || capture === ownerCapture) capture = null
    await oldCapture?.stop()
    if (state.value === 'connecting' || state.value === 'transcribing') state.value = 'idle'
    return false
  }

  async function startGated(): Promise<boolean> {
    const run = ++generation
    latestStartRun = run
    sentSamples = 0
    gate = null
    finalNotified = false
    outcomeReported = false
    cancelledLocally = false
    waitingFinal = false
    serverNotice = null
    segReset()
    state.value = 'recording'
    const makeCapture = options.captureFactory ?? useAudioCapture
    const cap = makeCapture({ sampleRate: TARGET_SAMPLE_RATE, onFrame: sendFrame })
    capture = cap
    try {
      await cap.start()
    } catch (err) {
      if (generation === run && !cancelledLocally && !disposed) {
        const mic = micFailureMessage(err)
        state.value = 'idle'
        capture = null
        void cap.stop()
        notifyOutcome(mic.message, false, mic.code)
      }
      return false
    }
    rate = cap.sampleRate.value || TARGET_SAMPLE_RATE
    if (disposed || generation !== run || capture !== cap || state.value !== 'recording') {
      return false
    }
    void loadVadParams(run)
    return true
  }

  async function start(): Promise<boolean> {
    if (disposed || state.value !== 'idle') return false
    // 登记等待代次：等待释放期间收到 cancel 会推进 generation，start 必须放弃。
    const waitingGeneration = generation
    await stopCompletion
    if (disposed || state.value !== 'idle' || generation !== waitingGeneration) return false
    if (gated) return startGated()
    const run = ++generation
    latestStartRun = run
    state.value = 'connecting'
    sentSamples = 0
    gate = null
    finalNotified = false
    outcomeReported = false
    cancelledLocally = false
    waitingFinal = false
    serverNotice = null
    let current: WebSocket
    try {
      const factory = options.wsFactory ?? ((url: string) => new WebSocket(url))
      current = factory(uplinkUrl(!!options.discardOnAsrFailure))
      socket = current
      current.binaryType = 'arraybuffer'
    } catch {
      if (options.discardOnAsrFailure) {
        notifyOutcome('无法建立语音连接，请检查服务器地址格式是否正确', false)
      }
      return abortStart()
    }
    const opened = await waitOpen(current, OPEN_TIMEOUT_MS)
    if (!opened.ok || disposed || generation !== run || socket !== current
      || (options.discardOnAsrFailure && current.readyState !== WebSocket.OPEN)) {
      if (options.discardOnAsrFailure && !disposed && !cancelledLocally && generation === run) {
        if (opened.closeCode === 4401) {
          notifyOutcome('访问令牌无效或已过期，请在设置里更新访问令牌', false)
        } else if (opened.ok && current.readyState !== WebSocket.OPEN) {
          notifyOutcome('语音连接刚建立即被关闭，请检查服务端语音服务状态后重试', false)
        } else {
          const probed = await probeHttpConnectFailure()
          if (!disposed && !cancelledLocally && generation === run) {
            notifyOutcome(probed.message, false)
          }
        }
      }
      return abortStart(current)
    }
    current.addEventListener('close', onServerClose)
    current.addEventListener('message', onMessage)
    const makeCapture = options.captureFactory ?? useAudioCapture
    const cap = makeCapture({ sampleRate: TARGET_SAMPLE_RATE, onFrame: sendFrame })
    capture = cap
    state.value = 'recording'
    try {
      await cap.start()
    } catch (err) {
      if (options.discardOnAsrFailure && generation === run) {
        const mic = micFailureMessage(err)
        notifyOutcome(mic.message, false)
      }
      return abortStart(current, cap)
    }
    rate = TARGET_SAMPLE_RATE
    if (disposed || generation !== run || capture !== cap
      || (options.discardOnAsrFailure && current.readyState !== WebSocket.OPEN)) {
      if (options.discardOnAsrFailure && !outcomeReported && !cancelledLocally
        && generation === run && current.readyState !== WebSocket.OPEN) {
        notifyOutcome('语音连接在启动麦克风期间被关闭，未能开始收音', false)
      }
      return abortStart(current, cap)
    }
    limitTimer = setTimeout(() => void stop('timeout'), MAX_DURATION_MS)
    return true
  }

  function stopLegacy(reason: CallStopReason): Promise<void> {
    state.value = 'idle'
    generation += 1
    const run = generation
    pendingStopReason = reason
    clearLimit()
    const oldCapture = capture
    capture = null
    const current = socket
    socket = null
    detach(current)
    stopCompletion = (async () => {
      await oldCapture?.stop()
      if (latestStartRun > run) return
      const finalReason = pendingStopReason === 'cancel' ? 'cancel' : reason
      if (current && current.readyState === WebSocket.OPEN) {
        try {
          current.send(JSON.stringify(
            finalReason === 'cancel'
              ? { type: 'cancel' }
              : { type: 'end', reason: finalReason === 'manual' ? 'manual' : 'auto' },
          ))
          current.close(1000, finalReason === 'cancel' ? 'call cancelled' : 'end')
        } catch { /* 断连由服务端按 end 处理 */ }
      }
    })()
    return stopCompletion.then(() => {
      if (generation !== run || pendingStopReason === 'cancel') return
      if (!sentEnough()) {
        options.onIgnored?.()
        return
      }
      notifyFinal()
    })
  }

  function stopDiscard(reason: CallStopReason): Promise<void> {
    if (state.value !== 'recording') {
      if (reason === 'cancel' && (state.value === 'connecting' || state.value === 'transcribing')) {
        cancelledLocally = true
        waitingFinal = false
        generation += 1
        clearLimit()
        const current = socket
        socket = null
        detach(current)
        state.value = 'idle'
        if (current && current.readyState <= WebSocket.OPEN) {
          try { current.close(1000, 'call cancelled') } catch { /* 已关闭 */ }
        }
      }
      return stopCompletion
    }
    clearLimit()
    const oldCapture = capture
    capture = null
    pendingStopReason = reason
    const current = socket
    return (async () => {
      await oldCapture?.stop()
      const finalReason = pendingStopReason === 'cancel' ? 'cancel' : reason
      if (finalReason === 'cancel') {
        cancelledLocally = true
        waitingFinal = false
        state.value = 'idle'
        detach(current)
        socket = null
        if (current && current.readyState <= WebSocket.OPEN) {
          try {
            current.send(JSON.stringify({ type: 'cancel' }))
            current.close(1000, 'call cancelled')
          } catch { /* 已断 */ }
        }
        return
      }
      if (!current || current.readyState !== WebSocket.OPEN || disposed || cancelledLocally) {
        state.value = 'idle'
        detach(current)
        socket = null
        if (!cancelledLocally && !disposed) {
          notifyOutcome('语音连接已断开，未能完成本次识别，请重试', false)
        }
        return
      }
      try {
        current.send(JSON.stringify({
          type: 'end',
          reason: finalReason === 'manual' ? 'manual' : 'auto',
        }))
      } catch {
        state.value = 'idle'
        reportSendBroken()
        return
      }
      // 保持连接由服务端识别完后主动关闭：onServerClose 决定走 onFinal 还是原因提示
      state.value = 'transcribing'
      waitingFinal = true
      limitTimer = setTimeout(() => {
        if (!waitingFinal) return
        waitingFinal = false
        const s = socket
        socket = null
        detach(s)
        try { s?.close(1000, 'end wait timeout') } catch { /* 已断 */ }
        state.value = 'idle'
        notifyOutcome('等待服务端识别结果超时，请检查网络后再试', false)
      }, DISCARD_WAIT_FINAL_MS)
    })()
  }

  function reportSendBroken(): void {
    const s = socket
    socket = null
    detach(s)
    try { s?.close(1000, 'send failed') } catch { /* 已断 */ }
    notifyOutcome('语音连接发送失败，未能完成本次识别，请重试', false)
  }

  function stop(reason: CallStopReason = 'manual'): Promise<void> {
    if (gated) {
      return stopGated(reason)
    }
    if (!options.discardOnAsrFailure) {
      if (state.value !== 'recording') {
        if (reason === 'cancel') {
          generation += 1
          pendingStopReason = 'cancel'
          if (state.value === 'connecting') {
            const current = socket
            socket = null
            detach(current)
            state.value = 'idle'
            if (current && current.readyState <= WebSocket.OPEN) {
              try { current.close(1000, 'call cancelled') } catch { /* 已关闭 */ }
            }
          }
        }
        return stopCompletion
      }
      return stopLegacy(reason)
    }
    return stopDiscard(reason)
  }

  function dispose(): void {
    if (disposed) return
    cancelledLocally = true
    waitingFinal = false
    disposed = true
    void stop('cancel')
  }

  return { state, start, stop, dispose }
}
