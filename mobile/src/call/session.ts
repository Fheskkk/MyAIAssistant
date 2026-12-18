/** 单轮流式 ASR：上行 PCM16 WS + 客户端 VAD + 60 秒上限。 */

import { ref, type Ref } from 'vue'
import { joinUrl } from '../api/client'
import { settings } from '../stores/settings'
import { useAudioCapture, type AudioCapture } from './capture'
import { VadGate, type VadState } from './vad'

export type CallSessionState = 'idle' | 'connecting' | 'recording'
export type CallStopReason = 'manual' | 'vad' | 'timeout' | 'cancel'

export interface CallSessionOptions {
  sessionId: string
  onPartial?: (text: string) => void
  /** 正常收尾且音频达到最短时长：本轮将产生识别结果或空回合通知。 */
  onFinal?: () => void
  /** 音频过短，服务端零事件：连续通话应直接重新聆听。 */
  onIgnored?: () => void
  /** 录音中连接失败；连续通话应结束，避免快速重连刷屏。 */
  onFailure?: (message: string) => void
  captureFactory?: (options: { sampleRate: number; onFrame: (pcm: Int16Array) => void }) => AudioCapture
  wsFactory?: (url: string) => WebSocket
}

const TARGET_SAMPLE_RATE = 16000
const MAGIC = [0x4d, 0x41, 0x41, 0x53]
const HEADER_BYTES = 8
const MAX_DURATION_MS = 60000
const OPEN_TIMEOUT_MS = 5000
const MIN_AUDIO_MS = 100
const NO_FINAL_CLOSE_CODES = [1003, 1008, 1009, 1013]
const VAD_THRESHOLD_DB = -40
const VAD_SILENCE_MS = 1000
const VAD_MIN_SPEECH_MS = 200

export function packUplinkFrame(pcm: Int16Array, sampleRate: number): ArrayBuffer {
  const buffer = new ArrayBuffer(HEADER_BYTES + pcm.length * 2)
  const bytes = new Uint8Array(buffer)
  bytes.set(MAGIC, 0)
  const view = new DataView(buffer)
  view.setUint32(4, sampleRate, true)
  for (let i = 0; i < pcm.length; i++) view.setInt16(HEADER_BYTES + i * 2, pcm[i], true)
  return buffer
}

function uplinkUrl(sessionId: string): string {
  const url = new URL(joinUrl(settings.serverBase, `stream/${encodeURIComponent(sessionId)}/audio`))
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  if (settings.apiToken) url.searchParams.set('token', settings.apiToken)
  return url.href
}

function waitOpen(socket: WebSocket, timeoutMs: number): Promise<boolean> {
  if (socket.readyState === WebSocket.OPEN) return Promise.resolve(true)
  return new Promise((resolve) => {
    const done = (ok: boolean) => {
      clearTimeout(timer)
      socket.removeEventListener('open', onOpen)
      socket.removeEventListener('error', onFail)
      socket.removeEventListener('close', onFail)
      resolve(ok)
    }
    const onOpen = () => done(true)
    const onFail = () => done(false)
    const timer = setTimeout(() => done(false), timeoutMs)
    socket.addEventListener('open', onOpen)
    socket.addEventListener('error', onFail)
    socket.addEventListener('close', onFail)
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
    if (finalNotified) return
    finalNotified = true
    options.onFinal?.()
  }

  function sendFrame(pcm: Int16Array): void {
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
      const frame = JSON.parse(event.data) as { type?: unknown; text?: unknown }
      if (frame.type === 'asr_partial' && typeof frame.text === 'string') options.onPartial?.(frame.text)
    } catch { /* 非 JSON 忽略 */ }
  }

  function detach(current: WebSocket | null): void {
    if (!current) return
    current.removeEventListener('close', onServerClose)
    current.removeEventListener('message', onMessage)
  }

  function onServerClose(event: CloseEvent): void {
    if (state.value !== 'recording') return
    state.value = 'idle'
    clearLimit()
    const oldCapture = capture
    capture = null
    void oldCapture?.stop()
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
    if (state.value === 'connecting') state.value = 'idle'
    return false
  }

  async function start(): Promise<boolean> {
    if (disposed || state.value !== 'idle') return false
    // 登记等待代次：等待释放期间收到 cancel 会推进 generation，start 必须放弃。
    const waitingGeneration = generation
    await stopCompletion
    if (disposed || state.value !== 'idle' || generation !== waitingGeneration) return false
    const run = ++generation
    latestStartRun = run
    state.value = 'connecting'
    sentSamples = 0
    gate = null
    finalNotified = false
    let current: WebSocket
    try {
      const factory = options.wsFactory ?? ((url: string) => new WebSocket(url))
      current = factory(uplinkUrl(options.sessionId))
      socket = current
      current.binaryType = 'arraybuffer'
    } catch {
      return abortStart()
    }
    if (!(await waitOpen(current, OPEN_TIMEOUT_MS)) || disposed || generation !== run || socket !== current) {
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
    } catch {
      return abortStart(current, cap)
    }
    rate = TARGET_SAMPLE_RATE
    if (disposed || generation !== run || capture !== cap) {
      return abortStart(current, cap)
    }
    limitTimer = setTimeout(() => void stop('timeout'), MAX_DURATION_MS)
    return true
  }

  function stop(reason: CallStopReason = 'manual'): Promise<void> {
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
      // 只有后续真正进入启动流程的新代次才接管；挂断升级 cancel 仍需送达。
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

  function dispose(): void {
    if (disposed) return
    disposed = true
    void stop('cancel')
  }

  return { state, start, stop, dispose }
}
