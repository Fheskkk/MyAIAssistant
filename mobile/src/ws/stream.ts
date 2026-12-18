/**
 * ws/stream ——移动端下行流客户端（/stream/{sid}?token=）。
 *
 * 与桌面端同语义、按需裁剪：
 * - 断线自动重连：500ms 起指数退避、5s 封顶（±250ms 抖动防同步风暴）；
 * - 4401 = 令牌被拒（deny-before-accept）：置 auth-failed，不再重连；
 * - 断线不重放（后端语义）：重连成功后由上层拉 GET /history 差集补齐；
 * - 连接看门狗：10s 未 OPEN 强制关闭走重连（半开连接不悬挂）。
 *
 * 帧解析覆盖文字对话与前台通话所需事件：chunk（文本增量）、done、run_state、
 * confirm_request、user_message，以及 ASR、流式/整段音频和打断确认。
 * 其余帧（emotion/citations/tool_*）忽略——未知 type 不当作收尾
 * （真实后端每轮必发 done）。
 */

export type StreamStatus = 'connecting' | 'open' | 'reconnecting' | 'closed'

export interface ConfirmRequestEvent {
  id: string
  question: string
  options: string[]
}

export interface RunStateEvent {
  turnRef: string
  state: string
}

export interface UserMessageEvent {
  eventId: string
  ts: string
  content: string
}

/** 斜杠命令结果帧：命令不落 message，结果通过本帧回显。 */
export interface CommandFrameEvent {
  name: string
  summary: string
}

export interface AudioChunkHeader {
  speechId: string
  seq: number
  sampleRate: number
  channels: number
  encoding: 'pcm16'
  generation?: number
  part?: number
}

export interface AudioFrameEvent {
  assetId: string
  format: string
  speechId?: string
  seq?: number
  generation?: number
}

export interface AudioDoneEvent {
  speechId: string
  seq: number
  generation?: number
}

export interface UserActivityEvent {
  interruptedSpeechId: string | null
  generation?: number
}

export interface ParsedFrame {
  delta?: string
  done?: boolean
  runState?: RunStateEvent
  confirmRequest?: ConfirmRequestEvent
  userMessage?: UserMessageEvent
  command?: CommandFrameEvent
  audio?: AudioFrameEvent
  audioChunk?: AudioChunkHeader
  audioDone?: AudioDoneEvent
  asrPartial?: { text: string }
  asrDiscarded?: boolean
  userActivity?: UserActivityEvent
}

export interface StreamHandlers {
  onDelta?: (delta: string) => void
  onDone?: () => void
  onRunState?: (event: RunStateEvent) => void
  onConfirmRequest?: (event: ConfirmRequestEvent) => void
  onUserMessage?: (event: UserMessageEvent) => void
  onCommand?: (event: CommandFrameEvent) => void
  onAudio?: (event: AudioFrameEvent) => void
  onAudioChunk?: (header: AudioChunkHeader) => void
  onAudioBinary?: (header: AudioChunkHeader, bytes: ArrayBuffer) => void
  onAudioDone?: (event: AudioDoneEvent) => void
  onAsrPartial?: (event: { text: string }) => void
  onAsrDiscarded?: () => void
  onUserActivity?: (event: UserActivityEvent) => void
  onStatus?: (status: StreamStatus) => void
  onAuthFailed?: () => void
}

type TimerHandle = ReturnType<typeof setTimeout>

export interface StreamDeps {
  wsFactory?: (url: string) => WebSocket
  setTimer?: (fn: () => void, ms: number) => TimerHandle
  clearTimer?: (handle: TimerHandle) => void
  random?: () => number
}

const RECONNECT_BASE_DELAY_MS = 500
const RECONNECT_MAX_DELAY_MS = 5000
const CONNECT_WATCHDOG_MS = 10000

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNonNegInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0
}

function parseAudioChunk(frame: Record<string, unknown>): AudioChunkHeader | null {
  const speechId = typeof frame.speech_id === 'string' ? frame.speech_id : ''
  if (!speechId || !isNonNegInt(frame.seq)) return null
  const sampleRate = frame.sample_rate
  if (typeof sampleRate !== 'number' || !Number.isFinite(sampleRate) || sampleRate <= 0) return null
  const channels = frame.channels === undefined ? 1 : frame.channels
  if (!isNonNegInt(channels) || channels < 1) return null
  if (frame.encoding !== undefined && frame.encoding !== 'pcm16') return null
  const header: AudioChunkHeader = {
    speechId,
    seq: frame.seq,
    sampleRate,
    channels,
    encoding: 'pcm16',
  }
  if (isNonNegInt(frame.part)) header.part = frame.part
  if (isNonNegInt(frame.generation)) header.generation = frame.generation
  return header
}

function optionalSpeechFields(frame: Record<string, unknown>): {
  speechId?: string
  seq?: number
  generation?: number
} {
  const fields: ReturnType<typeof optionalSpeechFields> = {}
  if (typeof frame.speech_id === 'string' && frame.speech_id) fields.speechId = frame.speech_id
  if (isNonNegInt(frame.seq)) fields.seq = frame.seq
  if (isNonNegInt(frame.generation)) fields.generation = frame.generation
  return fields
}

export function parseStreamFrame(text: string): ParsedFrame {
  const trimmed = text.trim()
  if (!trimmed || !trimmed.startsWith('{')) return {}
  let frame: unknown
  try {
    frame = JSON.parse(trimmed)
  } catch {
    return {}
  }
  if (!isRecord(frame)) return {}
  const type = typeof frame.type === 'string' ? frame.type : ''
  switch (type) {
    case 'chunk':
      return typeof frame.delta === 'string' && frame.delta ? { delta: frame.delta } : {}
    case 'done':
      return { done: true }
    case 'run_state': {
      const state = typeof frame.state === 'string' ? frame.state.trim() : ''
      if (!state) return {}
      return {
        runState: {
          turnRef: typeof frame.turn_ref === 'string' ? frame.turn_ref : '',
          state,
        },
      }
    }
    case 'confirm_request': {
      const question = typeof frame.question === 'string' ? frame.question : ''
      const options = Array.isArray(frame.options)
        ? frame.options.filter((item): item is string => typeof item === 'string' && !!item)
        : []
      if (!question && !options.length) return {}
      return {
        confirmRequest: {
          id: typeof frame.id === 'string' ? frame.id : '',
          question,
          options,
        },
      }
    }
    case 'user_message': {
      const eventId = typeof frame.event_id === 'string' ? frame.event_id : ''
      const content = typeof frame.content === 'string' ? frame.content : ''
      if (!eventId || !content) return {}
      return {
        userMessage: {
          eventId,
          ts: typeof frame.ts === 'string' ? frame.ts : '',
          content,
        },
      }
    }
    case 'command': {
      const name = typeof frame.name === 'string' ? frame.name.trim() : ''
      const summary = typeof frame.result_summary === 'string' ? frame.result_summary : ''
      if (!name && !summary) return {}
      return { command: { name, summary } }
    }
    case 'audio_chunk': {
      const header = parseAudioChunk(frame)
      return header ? { audioChunk: header } : {}
    }
    case 'audio_done': {
      const speechId = typeof frame.speech_id === 'string' ? frame.speech_id : ''
      if (!speechId || !isNonNegInt(frame.seq)) return {}
      return { audioDone: { speechId, seq: frame.seq, ...optionalSpeechFields(frame) } }
    }
    case 'audio': {
      const assetId = typeof frame.asset_id === 'string' ? frame.asset_id : ''
      if (!assetId.startsWith('ast_')) return {}
      return {
        audio: {
          assetId,
          format: typeof frame.format === 'string' && frame.format ? frame.format : 'mp3',
          ...optionalSpeechFields(frame),
        },
      }
    }
    case 'asr_partial':
      return typeof frame.text === 'string' ? { asrPartial: { text: frame.text } } : {}
    case 'asr_discarded':
      return { asrDiscarded: true }
    case 'user_activity':
      return {
        userActivity: {
          interruptedSpeechId:
            typeof frame.interrupted_speech_id === 'string' && frame.interrupted_speech_id
              ? frame.interrupted_speech_id
              : null,
          ...(isNonNegInt(frame.generation) ? { generation: frame.generation } : {}),
        },
      }
    default:
      return {}
  }
}

export class StreamConnection {
  private readonly url: string
  private readonly handlers: StreamHandlers
  private readonly deps: Required<StreamDeps>
  private socket: WebSocket | null = null
  private reconnectTimer: TimerHandle | null = null
  private watchdogTimer: TimerHandle | null = null
  private attempts = 0
  private disposed = false
  private currentStatus: StreamStatus = 'closed'
  /** audio_chunk 与紧随其后的二进制 PCM 配对；任何其他文本帧都会清空。 */
  private pendingAudioHeader: AudioChunkHeader | null = null

  constructor(url: string, handlers: StreamHandlers, deps?: StreamDeps) {
    this.url = url
    this.handlers = handlers
    this.deps = {
      wsFactory: deps?.wsFactory ?? ((target) => new WebSocket(target)),
      setTimer: deps?.setTimer ?? ((fn, ms) => setTimeout(fn, ms)),
      clearTimer: deps?.clearTimer ?? ((handle) => clearTimeout(handle)),
      random: deps?.random ?? Math.random,
    }
  }

  get status(): StreamStatus {
    return this.currentStatus
  }

  connect(): void {
    if (this.disposed) return
    if (
      this.socket
      && (this.socket.readyState === WebSocket.CONNECTING || this.socket.readyState === WebSocket.OPEN)
    ) {
      return
    }
    this.clearReconnectTimer()
    this.setStatus(this.attempts === 0 ? 'connecting' : 'reconnecting')

    const socket = this.deps.wsFactory(this.url)
    this.socket = socket
    this.pendingAudioHeader = null
    try {
      socket.binaryType = 'arraybuffer'
    } catch {
      /* 测试替身或旧 WebView：保留 Blob 兼容分支 */
    }
    this.armWatchdog(socket)

    socket.addEventListener('open', () => {
      if (this.socket !== socket) return
      this.attempts = 0
      this.clearWatchdog()
      this.pendingAudioHeader = null
      this.setStatus('open')
    })
    socket.addEventListener('message', (event: MessageEvent) => {
      if (this.socket !== socket) return
      if (typeof event.data !== 'string') {
        const header = this.pendingAudioHeader
        this.pendingAudioHeader = null
        if (!header) return
        if (event.data instanceof ArrayBuffer) {
          this.handlers.onAudioBinary?.(header, event.data)
        } else if (event.data instanceof Blob) {
          void event.data.arrayBuffer().then((bytes) => {
            if (this.socket === socket) this.handlers.onAudioBinary?.(header, bytes)
          }).catch(() => undefined)
        }
        return
      }
      const frame = parseStreamFrame(event.data)
      this.pendingAudioHeader = frame.audioChunk ?? null
      if (frame.delta) this.handlers.onDelta?.(frame.delta)
      if (frame.runState) this.handlers.onRunState?.(frame.runState)
      if (frame.confirmRequest) this.handlers.onConfirmRequest?.(frame.confirmRequest)
      if (frame.userMessage) this.handlers.onUserMessage?.(frame.userMessage)
      if (frame.command) this.handlers.onCommand?.(frame.command)
      if (frame.audio) this.handlers.onAudio?.(frame.audio)
      if (frame.audioChunk) this.handlers.onAudioChunk?.(frame.audioChunk)
      if (frame.audioDone) this.handlers.onAudioDone?.(frame.audioDone)
      if (frame.asrPartial) this.handlers.onAsrPartial?.(frame.asrPartial)
      if (frame.asrDiscarded) this.handlers.onAsrDiscarded?.()
      if (frame.userActivity) this.handlers.onUserActivity?.(frame.userActivity)
      if (frame.done) this.handlers.onDone?.()
    })
    socket.addEventListener('error', () => {
      /* 错误统一走 close 处理 */
    })
    socket.addEventListener('close', (event: CloseEvent) => {
      if (this.socket !== socket) return
      this.socket = null
      this.clearWatchdog()
      if (event?.code === 4401) {
        this.setStatus('closed')
        this.handlers.onAuthFailed?.()
        return
      }
      this.scheduleReconnect()
    })
  }

  /** 通话打断等控制帧；非 OPEN 时静默失败，不排队。 */
  sendText(text: string): boolean {
    const socket = this.socket
    if (!socket || socket.readyState !== WebSocket.OPEN) return false
    try {
      socket.send(text)
      return true
    } catch {
      return false
    }
  }

  dispose(): void {
    this.disposed = true
    this.clearReconnectTimer()
    this.clearWatchdog()
    const socket = this.socket
    this.socket = null
    if (
      socket
      && (socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN)
    ) {
      try {
        socket.close(1000, 'client disposed')
      } catch {
        /* 已关闭/替身环境容忍 */
      }
    }
    this.setStatus('closed')
  }

  private scheduleReconnect(): void {
    if (this.disposed) return
    this.setStatus('reconnecting')
    const backoff = Math.min(RECONNECT_BASE_DELAY_MS * 2 ** this.attempts, RECONNECT_MAX_DELAY_MS)
    const delay = backoff + Math.floor(this.deps.random() * 250)
    this.attempts += 1
    this.clearReconnectTimer()
    this.reconnectTimer = this.deps.setTimer(() => {
      this.reconnectTimer = null
      this.connect()
    }, delay)
  }

  private armWatchdog(socket: WebSocket): void {
    this.clearWatchdog()
    this.watchdogTimer = this.deps.setTimer(() => {
      this.watchdogTimer = null
      if (this.socket !== socket) return
      if (socket.readyState === WebSocket.CONNECTING) {
        try {
          socket.close()
        } catch {
          /* 忽略 */
        }
      }
    }, CONNECT_WATCHDOG_MS)
  }

  private setStatus(status: StreamStatus): void {
    if (this.currentStatus === status) return
    this.currentStatus = status
    this.handlers.onStatus?.(status)
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      this.deps.clearTimer(this.reconnectTimer)
      this.reconnectTimer = null
    }
  }

  private clearWatchdog(): void {
    if (this.watchdogTimer !== null) {
      this.deps.clearTimer(this.watchdogTimer)
      this.watchdogTimer = null
    }
  }
}
