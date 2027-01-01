/**
 * ws/stream ——WS 流客户端（单时间线：一条全局下行 /stream，全部连接同帧广播）。
 *
 * - 一律使用全局 WebSocket 构造器（浏览器标准形态；测试以全局替身拦截；
 *   禁第三方 WS 库——亦为 Tauri 兼容要求）。
 * - 断线自动重连：初始延迟 500ms（≤1000ms 约定），指数退避、5s 封顶；
 * 退避曲线不作断言，只锁判定窗内重连成功。
 * - 不缓冲不重放：客户端只追加增量，重连后不回放既有消息。
 * - 帧解析 parseStreamFrame：只接受当前后端 JSON 文本帧——
 *   {type:'chunk', session_id, delta} 产生文本增量，{type:'done'} 产生收尾；
 *   非 JSON、无 type、未知 type 与畸形字段不产文本或收尾（也不断流）。
 * -  扩展（统一确认卡）：{type:'confirm_request'} 请求帧与 {type:'confirm_result'}
 *   终态帧解析为结构化事件。服务端从不发送「工具开始」帧（旧解析分支已删除）。
 * -  扩展（白名单第六族帧）：{type:'emotion', label} 显式识别
 *   为非收尾元数据帧——label 合法字符串 → {emotion:{label}} 解析产物（与 chunk/audio
 *   平级）；label 畸形（缺失/非串/空串）→ 忽略整帧零产物且不触发 done。
 *   其余未知 type 同样忽略。
 * -  扩展（形象动作帧）：{type:'avatar_action', session_id, request_id, avatar_id,
 *   action, capability_id, fade_ms} 显式认帧为非收尾元数据帧——action 只认
 *   expression_on|expression_off|clear_expressions|motion 四值，除 clear_expressions 外
 *   capability_id 必填；未知 action / 缺 capability_id / 字段畸形 → 忽略整帧零产物且
 *   不触发 done（帧内不下发文件路径，客户端只认 capability_id 查本地 descriptor）。
 * -  扩展（tool_result 资产帧）：{type:'tool_result', call_id,
 *   tool_name, assets} 显式识别为非收尾元数据帧——assets 过滤为 ast_ 前缀串，非空 →
 *   {toolResult:{callId, toolName, assets}}；畸形（无合法 asset）→ 忽略整帧零产物且
 *   不触发 done（与 emotion/audio 畸形忽略规则一致）。
 * - 扩展：流式音频帧：{type:'audio_chunk'}
 *   header → {audioChunk:{speechId,seq,sampleRate,channels,encoding[,part]}}；
 *   {type:'audio_done'} → {audioDone:{speechId,seq}}（该句权威结束，非回合收尾）；
 *   畸形 → 忽略整帧零产物且不触发 done。二进制帧（Blob/ArrayBuffer）在 socket 层先于
 *   parseStreamFrame 分流：与最近一条 audio_chunk header 配对后经 onAudioBinary
 *   (header, bytes) 回调；无 header 的孤儿二进制丢弃并计数（console.debug）。
 * - 扩展（上行识别中间结果）：{type:'asr_partial', text} →
 *   {asrPartial:{text}}，非收尾元数据帧；text 非串 →
 *   忽略整帧零产物且不触发 done。final 不发帧（落事件后走既有 chunk 流）。
 * - 扩展（实时语音落账投影 / 空回合丢弃）：{type:'user_message', event_id, content, ts,
 *   assets} → {userMessage}；{type:'asr_discarded'} → {asrDiscarded:true}。两者均为非收尾
 *   元数据帧；畸形 user_message 忽略整帧。
 * - 扩展（打断确认）：{type:'user_activity', interrupted_speech_id} →
 *   {userActivity:{interruptedSpeechId}}，非收尾元数据帧。
 * - 扩展（引用帧）：{type:'citations', session_id, citations:[CitationDTO...]}
 *   显式认帧为非收尾元数据帧；非法条目过滤、
 *   空数组 → 零引用条（不触发收尾）。
 * - 扩展（截屏控制帧族）：{type:'capture_request'|'capture_result'|
 *   'capture_error'} 在下行认领后交壳捕获管线（shell/capture）——capture_request
 *   触发光标屏捕获并经同一下行连接回帧（上行 /audio 仅录音时存在）；
 *   回帧类型下行收到即忽略。认领先于 parseStreamFrame，避免 capture_* 控制帧
 *   被当作未知帧丢弃；非 capture 帧零行为差。
 *   每次捕获（成功/失败）经 stores/captureBadge 触发壳端角标（可感知面，
 *   纯本地零上报）。
 */
import { currentProfileScope, readStoredApiToken } from '../api/base'
import { markConnectionAuthFailed } from '../stores/connection'
import { connectionEpoch } from '../stores/connectionEpoch'
import { currentApiBase, toWsUrl } from '../api/client'
// capture 控制帧族管线 + 壳端角标通知面（依赖方向：ws → shell/store
// 单向，shell/capture 零回指本件——无环）
import { createShellCapture } from '../shell/capture'
import { notifyCaptureBadge } from '../stores/captureBadge'
import { toConfirmStatus } from '../chat/confirmCard'
import type { ConfirmStatus } from '../chat/confirmCard'

export type StreamStatus = 'connecting' | 'open' | 'reconnecting' | 'closed'

export interface ConfirmRequestEvent {
  id: string
  question: string
  options: string[]
  /** 卡片标题（可选；缺省由界面兜底） */
  title?: string
  /** 确认流提案 id（确认时配对用；缺省 = id） */
  proposalId?: string
}

/**confirm_result 终态回执（契约状态 executed/rejected/expired/failed/unknown；
 *  同一提案的后到终态覆盖先到） */
export interface ConfirmResultEvent {
  /** 提案 id（卡片配对键；`proposal_id` 缺省回退 `id`） */
  proposalId: string
  /** 服务端回执的 id（契约要求与 proposal_id 相同） */
  id: string
  status: ConfirmStatus
  /** 给用户看的中文（与 POST /chat 响应同源；缺席时由界面兜底） */
  message: string
}

/**audio 附加帧（与 chunk 平级——句级 TTS 合成产物投递载体）；
 *  speech_id/seq 让流式句的留档帧据此免重复自动播放 */
export interface AudioFrameEvent {
  assetId: string
  format: string
  speechId: string
  seq?: number
  /** 会话内单调代次（旧代次迟到帧由播放层丢弃） */
  generation?: number
}

/**emotion 附加帧（情绪叠加层数据源——label 六族白名单在 契约；
 *  表情是唯一表达面，前端零 UI 文本呈现） */
export interface EmotionFrameEvent {
  label: string
}

/**avatar_action 帧（服务端工具下发的形象表情/动作指令——帧内只有 capability_id，
 *  文件路径不下发；客户端在自己已加载的 descriptor 里查，查不到即整帧忽略） */
export type AvatarActionKind = 'expression_on' | 'expression_off' | 'clear_expressions' | 'motion'

export interface AvatarActionFrameEvent {
  sessionId: string
  requestId: string
  /** 指令目标形象 id（与当前形象不一致 → 客户端忽略） */
  avatarId: string
  action: AvatarActionKind
  /** 目标能力 id（clear_expressions 自带空串，不参与查表） */
  capabilityId: string
  /** 过渡时长（毫秒；缺省 = 客户端默认，当前不消费） */
  fadeMs?: number
}

/**tool_result 资产帧（工具生成资产引用——tool-call 卡内图片渲染数据源） */
export interface ToolResultFrameEvent {
  callId: string
  toolName: string
  assets: string[]
}

/**audio_chunk header（紧随一帧二进制裸 PCM16 LE；part = >256KB 分片序号） */
export interface AudioChunkHeader {
  speechId: string
  seq: number
  sampleRate: number
  channels: number
  encoding: 'pcm16'
  part?: number
  /** 会话内单调代次（旧代次块由播放层丢弃并计数） */
  generation?: number
}

/**audio_done（该句最后一块之后的权威结束帧） */
export interface AudioDoneEvent {
  speechId: string
  seq: number
  generation?: number
}

/**asr_partial（实时识别中间结果——输入框回显数据源，不落事件流） */
export interface AsrPartialEvent {
  text: string
}

/**speech_notice（语音失败原因通知：非收尾元数据帧，不触发 done，不改动对话事实） */
export interface SpeechNoticeEvent {
  kind: 'asr' | 'tts'
  code: string
  message: string
}

/**user_message（实时语音 final 落账后的服务端投影——所有下行连接同收的上屏面；
 *  非收尾元数据帧。event_id 唯一，前端按此去重） */
export interface UserMessageEvent {
  eventId: string
  content: string
  ts: string
  assets: string[]
}

/**user_activity（服务端确认打断——该 speechId 的后续合成已取消；非回合收尾） */
export interface UserActivityEvent {
  interruptedSpeechId: string | null
  /** 被取消轮代次（新代次严格更大） */
  generation?: number
}

/**intention_notice（安排变更通知卡片：AI 添加/取消安排成功后广播；
 *  非收尾元数据帧。权威记录是已落账的 intention_created / intention_cancelled
 *  事件——GET /history 时间线按时间顺序返回卡片；帧上的 eventId/ts 供即时
 *  并入并与历史条目按 event_id 去重） */
export interface IntentionNoticeEvent {
  action: 'created' | 'cancelled'
  intentionId: string
  title: string
  horizon: string
  dueAt?: string
  recur?: string
  reason?: string
  eventId?: string
  ts?: string
}

/**指令结果帧：斜杠命令的用户可读回显 + 结构化 args（状态快照等）。
 *  命令不落 message。 */
export interface CommandFrameEvent {
  name: string
  summary: string
  args: Record<string, unknown>
}

/**运行终态帧：{type:'run_state', session_id, turn_ref, state}。
 *  只在 turn_execution 持久化后到达；非收尾元数据帧（不得触发 done）。 */
export interface RunStateEvent {
  sessionId: string
  turnRef: string
  state: string
}

/**引用 DTO（本轮知识引用的展示面；正文与引用分离）。
 *  event_id/version_hash 仅随帧传输，不进入可见文本。 */
export interface CitationDto {
  source: string
  source_type: string
  filename: string
  location: string
  excerpt?: string
  start?: number
  end?: number
  event_id?: string
  version_hash?: string
}

export interface ParsedStreamFrame {
  delta?: string
  done?: boolean
  confirmRequest?: ConfirmRequestEvent
  confirmResult?: ConfirmResultEvent
  audio?: AudioFrameEvent
  emotion?: EmotionFrameEvent
  avatarAction?: AvatarActionFrameEvent
  toolResult?: ToolResultFrameEvent
  audioChunk?: AudioChunkHeader
  audioDone?: AudioDoneEvent
  asrPartial?: AsrPartialEvent
  userMessage?: UserMessageEvent
  /**自动收尾的空回合丢弃通知（非收尾元数据帧；UI 据此立即重新收音） */
  asrDiscarded?: true
  userActivity?: UserActivityEvent
  citations?: CitationDto[]
  command?: CommandFrameEvent
  runState?: RunStateEvent
  speechNotice?: SpeechNoticeEvent
  intentionNotice?: IntentionNoticeEvent
}

export interface StreamHandlers {
  onDelta: (delta: string) => void
  onDone?: () => void
  onStatus?: (status: StreamStatus) => void
  /**confirm_request 请求帧（统一确认卡数据源） */
  onConfirmRequest?: (event: ConfirmRequestEvent) => void
  /**confirm_result 终态回执（卡片终态数据源；非收尾元数据帧） */
  onConfirmResult?: (event: ConfirmResultEvent) => void
  /**audio 附加帧（语音播放条数据源） */
  onAudio?: (event: AudioFrameEvent) => void
  /**emotion 附加帧（情绪叠加层数据源；可选挂接——不挂零影响） */
  onEmotion?: (event: EmotionFrameEvent) => void
  /**avatar_action 帧（服务端工具下发的表情/动作；可选挂接——不挂零影响） */
  onAvatarAction?: (event: AvatarActionFrameEvent) => void
  /**tool_result 资产帧（tool-call 卡图片渲染数据源；可选挂接——不挂零影响） */
  onToolResult?: (event: ToolResultFrameEvent) => void
  /**audio_chunk header（可选挂接；配对由 socket 层完成） */
  onAudioChunk?: (header: AudioChunkHeader) => void
  /**audio_done（该句权威结束；非回合收尾） */
  onAudioDone?: (event: AudioDoneEvent) => void
  /**二进制 PCM 帧（已与最近 header 配对；孤儿帧不回调） */
  onAudioBinary?: (header: AudioChunkHeader, bytes: ArrayBuffer) => void
  /**asr_partial（实时识别回显；非回合收尾） */
  onAsrPartial?: (event: AsrPartialEvent) => void
  /**user_message（实时语音 final 的用户消息投影；非回合收尾） */
  onUserMessage?: (event: UserMessageEvent) => void
  /**asr_discarded（自动收尾空回合被服务端丢弃；UI 立即重新收音） */
  onAsrDiscarded?: () => void
  /**user_activity（打断确认；非回合收尾） */
  onUserActivity?: (event: UserActivityEvent) => void
  /**citations（本轮知识引用；非回合收尾，空数组 = 零引用条） */
  onCitations?: (citations: CitationDto[]) => void
  /**command（斜杠指令结果；非回合收尾——命令不产对话 delta） */
  onCommand?: (event: CommandFrameEvent) => void
  /**run_state（真实运行终态；非收尾元数据帧——取消确认以此为准） */
  onRunState?: (event: RunStateEvent) => void
  /**speech_notice（语音失败原因通知；非收尾元数据帧——可选挂接，不挂即忽略） */
  onSpeechNotice?: (event: SpeechNoticeEvent) => void
  /**intention_notice（安排变更通知卡片；非收尾元数据帧——可选挂接，不挂即忽略） */
  onIntentionNotice?: (event: IntentionNoticeEvent) => void
}

const RECONNECT_BASE_DELAY_MS = 500
const RECONNECT_MAX_DELAY_MS = 5000

/** 服务端关闭码 → 可读说明（契约 §6 唯一定义在服务端 ws_contract.py）。
 *  仅用于诊断与重连决策文案，不改变既有重连曲线。 */
const CLOSE_CODE_NOTES: Record<number, string> = {
  1000: '连接正常关闭',
  1003: '服务端不接受该帧类型（1003）',
  1008: '服务端按策略关闭连接（1008）',
  1009: '帧超过服务端上限（1009）',
  1013: '服务暂时不可用（1013）',
  4401: '访问令牌无效或缺失（4401）',
}

/** 关闭码说明（'' 码 = 未知）。 */
export function describeStreamClose(code?: number): string {
  if (typeof code !== 'number') return '连接已关闭'
  return CLOSE_CODE_NOTES[code] ?? `连接已关闭（${code}）`
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNonNegInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0
}

/**audio_chunk header 校验（speech_id 非空串、seq 非负整数、sample_rate 正数；
 *  channels 缺省 1、encoding 缺省 pcm16，其余编码不可解 → 畸形） */
function parseAudioChunk(frame: Record<string, unknown>): AudioChunkHeader | null {
  const speechId = typeof frame.speech_id === 'string' ? frame.speech_id : ''
  if (!speechId || !isNonNegInt(frame.seq)) return null
  const sampleRate = frame.sample_rate
  if (typeof sampleRate !== 'number' || !Number.isFinite(sampleRate) || sampleRate <= 0) return null
  const channels = frame.channels === undefined ? 1 : frame.channels
  if (!isNonNegInt(channels) || channels < 1) return null
  if (frame.encoding !== undefined && frame.encoding !== 'pcm16') return null
  const header: AudioChunkHeader = { speechId, seq: frame.seq, sampleRate, channels, encoding: 'pcm16' }
  if (frame.part !== undefined) {
    if (!isNonNegInt(frame.part)) return null
    header.part = frame.part
  }
  if (isNonNegInt(frame.generation)) header.generation = frame.generation
  return header
}

function parseCitationRows(raw: unknown): CitationDto[] {
  if (!Array.isArray(raw)) return []
  const out: CitationDto[] = []
  for (const row of raw) {
    if (!isRecord(row)) continue
    const filename = typeof row.filename === 'string' ? row.filename : ''
    const location = typeof row.location === 'string' ? row.location : ''
    if (!filename || !location) continue
    const item: CitationDto = {
      source: typeof row.source === 'string' ? row.source : '',
      source_type: typeof row.source_type === 'string' ? row.source_type : '',
      filename,
      location,
    }
    if (typeof row.excerpt === 'string' && row.excerpt) item.excerpt = row.excerpt
    if (typeof row.start === 'number' && Number.isFinite(row.start)) item.start = row.start
    if (typeof row.end === 'number' && Number.isFinite(row.end)) item.end = row.end
    if (typeof row.event_id === 'string') item.event_id = row.event_id
    if (typeof row.version_hash === 'string') item.version_hash = row.version_hash
    out.push(item)
  }
  return out
}

/** confirm_request.options：兼容字符串数组与 {label/value/text} 对象数组。 */
function parseConfirmOptions(raw: unknown): string[] {
  if (!Array.isArray(raw)) return []
  const out: string[] = []
  for (const item of raw) {
    if (typeof item === 'string' && item) {
      out.push(item)
      continue
    }
    if (!isRecord(item)) continue
    const candidates = [item.label, item.title, item.text, item.name, item.value]
    const label = candidates.find((value): value is string => typeof value === 'string' && !!value)
    if (label) out.push(label)
  }
  return out
}

const AVATAR_ACTION_KINDS: readonly AvatarActionKind[] = [
  'expression_on',
  'expression_off',
  'clear_expressions',
  'motion',
]

/**
 * avatar_action 帧校验（非收尾元数据帧）：未知 action / 缺 avatar_id /
 * 非 clear_expressions 缺 capability_id / 字段类型畸形 → null（整帧忽略，
 * 不断流）。只保留能力 id 与形象 id，文件路径与模型名一律不认。
 */
function parseAvatarAction(frame: Record<string, unknown>): AvatarActionFrameEvent | null {
  const action = typeof frame.action === 'string' ? frame.action : ''
  if (!AVATAR_ACTION_KINDS.includes(action as AvatarActionKind)) return null
  const avatarId = typeof frame.avatar_id === 'string' ? frame.avatar_id : ''
  if (!avatarId) return null
  const capabilityId = typeof frame.capability_id === 'string' ? frame.capability_id : ''
  if (action !== 'clear_expressions' && !capabilityId) return null
  const rawSession = frame.session_id
  if (rawSession !== undefined && rawSession !== null && typeof rawSession !== 'string') return null
  const rawRequest = frame.request_id
  if (rawRequest !== undefined && rawRequest !== null && typeof rawRequest !== 'string') return null
  const rawFade = frame.fade_ms
  if (rawFade !== undefined && rawFade !== null) {
    if (typeof rawFade !== 'number' || !Number.isFinite(rawFade) || rawFade < 0) return null
  }
  const event: AvatarActionFrameEvent = {
    sessionId: typeof rawSession === 'string' ? rawSession : '',
    requestId: typeof rawRequest === 'string' ? rawRequest : '',
    avatarId,
    action: action as AvatarActionKind,
    capabilityId: action === 'clear_expressions' ? '' : capabilityId,
  }
  if (typeof rawFade === 'number') event.fadeMs = rawFade
  return event
}

export function parseStreamFrame(text: string): ParsedStreamFrame {
  const trimmed = text.trim()
  if (trimmed) {
    try {
      const frame: unknown = JSON.parse(trimmed)
      if (isRecord(frame)) {
        const type = typeof frame.type === 'string' ? frame.type : ''
        if (type === 'chunk') {
          return typeof frame.delta === 'string' && frame.delta ? { delta: frame.delta } : {}
        }
        if (type === 'done') return { done: true }
        if (type === 'confirm_request') {
          const options = parseConfirmOptions(frame.options)
          const question = typeof frame.question === 'string'
            ? frame.question
            : typeof frame.body === 'string'
              ? frame.body
              : typeof frame.text === 'string' ? frame.text : ''
          const id = typeof frame.id === 'string' && frame.id
            ? frame.id
            : typeof frame.action_id === 'string' && frame.action_id
              ? frame.action_id
              : typeof frame.proposal_id === 'string' ? frame.proposal_id : ''
          const title = typeof frame.title === 'string' && frame.title ? frame.title : undefined
          if (!id && !question && !options.length) return {}
          const confirmRequest: ConfirmRequestEvent = { id, question, options }
          if (title) confirmRequest.title = title
          if (typeof frame.proposal_id === 'string' && frame.proposal_id) {
            confirmRequest.proposalId = frame.proposal_id
          }
          return { confirmRequest }
        }
        if (type === 'confirm_result') {
          // 终态回执显式认帧（非收尾元数据帧）：proposal_id 缺省回退 id；
          // status 非法/缺失 → 忽略整帧（不得把未知状态当成功），也不触发 done。
          const proposalId = typeof frame.proposal_id === 'string' && frame.proposal_id
            ? frame.proposal_id
            : typeof frame.id === 'string' ? frame.id : ''
          const status = toConfirmStatus(frame.status)
          if (!proposalId || !status) return {}
          return {
            confirmResult: {
              proposalId,
              id: typeof frame.id === 'string' && frame.id ? frame.id : proposalId,
              status,
              message: typeof frame.message === 'string' ? frame.message : '',
            },
          }
        }
        if (type === 'audio') {
          // audio 帧解析（asset_id 必须是 ast_ 前缀形态、speech_id 非空——畸形帧忽略不炸流）
          const assetId = typeof frame.asset_id === 'string' ? frame.asset_id : ''
          const speechId = typeof frame.speech_id === 'string' ? frame.speech_id : ''
          if (!assetId.startsWith('ast_') || !speechId) return {}
          const audio: AudioFrameEvent = {
            assetId,
            format: typeof frame.format === 'string' ? frame.format : 'mp3',
            speechId,
          }
          if (isNonNegInt(frame.seq)) audio.seq = frame.seq
          if (isNonNegInt(frame.generation)) audio.generation = frame.generation
          return { audio }
        }
        if (type === 'audio_chunk') {
          // 流式音频头显式认帧；畸形帧忽略且不收尾
          const header = parseAudioChunk(frame)
          return header ? { audioChunk: header } : {}
        }
        if (type === 'audio_done') {
          const speechId = typeof frame.speech_id === 'string' ? frame.speech_id : ''
          if (!speechId || !isNonNegInt(frame.seq)) return {}
          const done: AudioDoneEvent = { speechId, seq: frame.seq }
          if (isNonNegInt(frame.generation)) done.generation = frame.generation
          return { audioDone: done }
        }
        if (type === 'asr_partial') {
          // 识别中间结果显式认帧（非收尾元数据帧）；text 畸形 → 忽略整帧且不收尾
          return typeof frame.text === 'string' ? { asrPartial: { text: frame.text } } : {}
        }
        if (type === 'user_message') {
          // 实时语音落账投影（非收尾元数据帧）：event_id/content 缺一即忽略整帧
          const eventId = typeof frame.event_id === 'string' ? frame.event_id : ''
          const content = typeof frame.content === 'string' ? frame.content : ''
          if (!eventId || !content) return {}
          const assets = Array.isArray(frame.assets)
            ? frame.assets.filter((a): a is string => typeof a === 'string' && a.startsWith('ast_'))
            : []
          return {
            userMessage: {
              eventId,
              content,
              ts: typeof frame.ts === 'string' ? frame.ts : '',
              assets,
            },
          }
        }
        if (type === 'asr_discarded') {
          // 自动收尾空回合丢弃：显式认帧为非收尾元数据帧
          return { asrDiscarded: true }
        }
        if (type === 'user_activity') {
          // 打断确认显式认帧为非收尾元数据帧
          const id = frame.interrupted_speech_id
          const activity: UserActivityEvent = {
            interruptedSpeechId: typeof id === 'string' && id ? id : null,
          }
          if (isNonNegInt(frame.generation)) activity.generation = frame.generation
          return { userActivity: activity }
        }
        if (type === 'emotion') {
          // emotion 帧显式认帧（白名单第六族——非收尾元数据帧）。label 合法
          // 字符串 → {emotion:{label}}；label 畸形（缺失/非串/空串）→ 忽略整帧零产物
          // 且不触发 done（「忽略 ≠ 收尾」——与 audio 畸形忽略规则一致，流继续）。
          // 未知 type 由末尾统一忽略。
          if (typeof frame.label !== 'string' || !frame.label) return {}
          return { emotion: { label: frame.label } }
        }
        if (type === 'avatar_action') {
          // 形象动作帧显式认帧（非收尾元数据帧）：action 白名单 + 必填字段
          // 校验，任何畸形 → 忽略整帧零产物且不触发 done（「忽略 ≠ 收尾」）。
          const avatarAction = parseAvatarAction(frame)
          return avatarAction ? { avatarAction } : {}
        }
        if (type === 'tool_result') {
          // 资产帧显式认帧（非收尾元数据帧）。assets 只收 ast_ 前缀串；无合法
          // asset → 忽略整帧零产物且不触发 done（「忽略 ≠ 收尾」）。
          const assets = Array.isArray(frame.assets)
            ? frame.assets.filter((a): a is string => typeof a === 'string' && /^ast_[0-9a-f]{32}$/.test(a))
            : []
          if (!assets.length) return {}
          return {
            toolResult: {
              callId: typeof frame.call_id === 'string' ? frame.call_id : '',
              toolName: typeof frame.tool_name === 'string' ? frame.tool_name : 'tool',
              assets,
            },
          }
        }
        if (type === 'citations') {
          // 引用帧显式认帧为非收尾元数据帧。
          // 畸形/空数组 → 零产物（空引用 = 零引用条，不触发收尾）。
          return { citations: parseCitationRows(frame.citations) }
        }
        if (type === 'run_state') {
          // 运行终态帧显式认帧为非收尾元数据帧。
          // state 缺失/非串 → 忽略整帧零产物且不触发收尾。
          const state = typeof frame.state === 'string' ? frame.state.trim() : ''
          if (!state) return {}
          return {
            runState: {
              sessionId: typeof frame.session_id === 'string' ? frame.session_id : '',
              turnRef: typeof frame.turn_ref === 'string' ? frame.turn_ref : '',
              state,
            },
          }
        }
        if (type === 'command') {
          // 指令结果帧显式认帧为非收尾元数据帧。
          // name/result_summary 非法（缺失/非串/空）→ 忽略整帧零产物且不触发收尾。
          const name = typeof frame.name === 'string' ? frame.name.trim() : ''
          const summary = typeof frame.result_summary === 'string' ? frame.result_summary : ''
          if (!name || !summary) return {}
          return {
            command: {
              name,
              summary,
              args: isRecord(frame.args) ? frame.args : {},
            },
          }
        }
        if (type === 'speech_notice') {
          // 语音失败原因通知：畸形忽略且不触发收尾（忽略 ≠ 收尾）。
          const kind = frame.kind === 'asr' || frame.kind === 'tts' ? frame.kind : null
          const code = typeof frame.code === 'string' ? frame.code.trim() : ''
          const message = typeof frame.message === 'string' ? frame.message.trim() : ''
          if (!kind || !code || !message) return {}
          return { speechNotice: { kind, code, message } }
        }
        if (type === 'intention_notice') {
          // 安排变更通知卡片：action 白名单 + 必填字段校验；畸形忽略整帧
          // 且不触发收尾（忽略 ≠ 收尾）。
          const action = frame.action === 'created' || frame.action === 'cancelled'
            ? frame.action
            : null
          const intentionId = typeof frame.intention_id === 'string' ? frame.intention_id : ''
          const title = typeof frame.title === 'string' ? frame.title : ''
          const horizon = typeof frame.horizon === 'string' ? frame.horizon : ''
          if (!action || !intentionId || !horizon) return {}
          const notice: IntentionNoticeEvent = { action, intentionId, title, horizon }
          if (typeof frame.due_at === 'string' && frame.due_at) notice.dueAt = frame.due_at
          if (typeof frame.recur === 'string' && frame.recur) notice.recur = frame.recur
          if (typeof frame.reason === 'string' && frame.reason) notice.reason = frame.reason
          if (typeof frame.event_id === 'string' && frame.event_id) notice.eventId = frame.event_id
          if (typeof frame.ts === 'string' && frame.ts) notice.ts = frame.ts
          return { intentionNotice: notice }
        }
        return {}
      }
    } catch {
      /* 非当前 JSON 帧：忽略 */
    }
  }
  return {}
}

/** 活跃连接登记：档案切换统一关闭，避免旧后端帧串入。 */
const liveStreams = new Set<StreamConnection>()

/** 当前活跃 WS 连接数（测试/观测面）。 */
export function activeStreamCount(): number {
  return liveStreams.size
}

/** 主动关闭全部 WS 连接（切换档案；幂等）。 */
export function closeAllStreams(): void {
  for (const stream of Array.from(liveStreams)) {
    stream.dispose()
  }
  liveStreams.clear()
}

export interface StreamConnectionOptions {
  /** 是否声明本连接支持屏幕捕获（桌面主窗=true；形象窗=false）。 */
  capture?: boolean
  /** 客户端类型（写进 WS 握手查询参数，服务端据此识别壳/非壳）。 */
  clientKind?: string
}

export class StreamConnection {
  private readonly handlers: StreamHandlers
  private readonly captureEnabled: boolean
  private readonly clientKind: string
  private ws: WebSocket | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private attempts = 0
  private disposed = false
  /** 连接归属的档案作用域：切换档案后旧连接不得重连/回填。 */
  private readonly scope: string
  /** 连接归属的代次：切换后迟到帧即使作用域相同也作废。 */
  private readonly epoch: number
  /**最近一条待配对 audio_chunk header（header 与二进制紧邻，单槽即可） */
  private pendingAudioHeader: AudioChunkHeader | null = null
  /**Blob 形态二进制按到达序串行解包（保配对与块序） */
  private binaryChain: Promise<void> = Promise.resolve()
  /** capture 帧族管线（每连接一份，send 绑定本连接下行 socket） */
  private captureEntry: { handleMessage: (text: string) => boolean } | null = null
  /**孤儿二进制丢弃计数（诊断面） */
  orphanBinaryCount = 0

  constructor(handlers: StreamHandlers, options: StreamConnectionOptions = {}) {
    this.handlers = handlers
    this.captureEnabled = options.capture !== false
    this.clientKind = options.clientKind || 'pc'
    this.scope = currentProfileScope()
    this.epoch = connectionEpoch.value
    liveStreams.add(this)
  }

  private scopeIsCurrent(): boolean {
    return !this.disposed
      && this.epoch === connectionEpoch.value
      && this.scope === currentProfileScope()
  }

  connect(): void {
    if (this.disposed) return
    if (!this.scopeIsCurrent()) {
      this.dispose()
      return
    }
    // 单连接守卫：同一时刻至多一条连接（重复帧 = 重复渲染）
    if (this.ws && (this.ws.readyState === WebSocket.CONNECTING || this.ws.readyState === WebSocket.OPEN)) {
      return
    }
    this.clearTimer()
    this.setStatus(this.attempts === 0 ? 'connecting' : 'reconnecting')
    // apiToken 非空 → WS URL 派生后附 ?token=（URLSearchParams
    // 编码——禁字符串拼接；token 含 +&= 类字符不破坏 URL）。token 空 → URL 逐字节不动。
    let url: string
    try {
      url = toWsUrl(currentApiBase(), 'stream')
    } catch {
      // 未配置档案 = 声明式离线，不隐式回落同源。
      this.setStatus('closed')
      return
    }
    const wsUrl = new URL(url)
    wsUrl.searchParams.set('client_kind', this.clientKind)
    wsUrl.searchParams.set('capture', this.captureEnabled ? '1' : '0')
    const token = readStoredApiToken()
    if (token) wsUrl.searchParams.set('token', token)
    url = wsUrl.href
    const socket = new WebSocket(url)
    this.ws = socket
    this.pendingAudioHeader = null
    // capture 管线挂接（每连接重建——send 绑定本连接 socket；
    // 回帧走常驻下行连接，上行 /audio 仅录音时存在）。角标经
    // stores/captureBadge（失败亦触发——每次捕获可感知；纯本地零上报）。
    this.captureEntry = createShellCapture({
      send: (frame) => {
        this.sendText(typeof frame === 'string' ? frame : JSON.stringify(frame))
      },
      showBadge: notifyCaptureBadge,
    })
    try {
      socket.binaryType = 'arraybuffer' // ：二进制同步到达（Blob 形态仍兼容）
    } catch {
      /* 替身环境容忍 */
    }
    // 一律 addEventListener（不用 onX 属性）：与浏览器标准一致；同时规避
    // "dispatchEvent 隐式调用 onX 属性 + ws-fake 手动调用 onX"的双重派发面。
    socket.addEventListener('open', () => {
      if (this.ws !== socket) return
      this.attempts = 0
      this.setStatus('open')
    })
    socket.addEventListener('message', (event: MessageEvent) => {
      if (this.ws !== socket) return
      // 档案已切换 → 旧连接立即作废（迟到帧零回填）。
      if (!this.scopeIsCurrent()) {
        this.dispose()
        return
      }
      if (typeof event.data !== 'string') {
        this.handleBinary(event.data)
        return
      }
      const data = event.data
      if (!data) return
      // capture 帧族认领（true = 已消费）——先于 parseStreamFrame，
      // 避免控制帧被当作未知帧丢弃。子串预探让其他帧族零额外 JSON 解析。
      if (data.includes('capture_') && this.captureEntry?.handleMessage(data) === true) return
      const frame = parseStreamFrame(data)
      if (frame.audioChunk) {
        this.pendingAudioHeader = frame.audioChunk
        this.handlers.onAudioChunk?.(frame.audioChunk)
      }
      if (frame.audioDone) this.handlers.onAudioDone?.(frame.audioDone)
      if (frame.delta) this.handlers.onDelta(frame.delta)
      if (frame.confirmRequest) this.handlers.onConfirmRequest?.(frame.confirmRequest)
      if (frame.confirmResult) this.handlers.onConfirmResult?.(frame.confirmResult)
      if (frame.audio) this.handlers.onAudio?.(frame.audio)
      if (frame.emotion) this.handlers.onEmotion?.(frame.emotion)
      if (frame.avatarAction) this.handlers.onAvatarAction?.(frame.avatarAction)
      if (frame.toolResult) this.handlers.onToolResult?.(frame.toolResult)
      if (frame.asrPartial) this.handlers.onAsrPartial?.(frame.asrPartial)
      if (frame.userMessage) this.handlers.onUserMessage?.(frame.userMessage)
      if (frame.asrDiscarded) this.handlers.onAsrDiscarded?.()
      if (frame.userActivity) this.handlers.onUserActivity?.(frame.userActivity)
      if (frame.citations) this.handlers.onCitations?.(frame.citations)
      if (frame.command) this.handlers.onCommand?.(frame.command)
      if (frame.runState) this.handlers.onRunState?.(frame.runState)
      if (frame.speechNotice) this.handlers.onSpeechNotice?.(frame.speechNotice)
      if (frame.intentionNotice) this.handlers.onIntentionNotice?.(frame.intentionNotice)
      if (frame.done) this.handlers.onDone?.()
    })
    socket.addEventListener('error', () => {
      /* 错误随 close 事件统一处理 */
    })
    socket.addEventListener('close', (event: CloseEvent) => {
      if (this.ws !== socket) return
      this.ws = null
      const code = event?.code
      // 4401 = 认证失败关闭（令牌被后端拒绝）——置 auth-failed 态
      // 且不再重连（状态留待用户改 token；其余关闭码维持原有重连语义——指数退避 5s 封顶）。
      if (code === 4401) {
        console.warn(`[stream] ${describeStreamClose(code)}，停止重连`)
        markConnectionAuthFailed()
        return
      }
      // 1003/1008/1009/1013 等异常码：给出可读说明，随后照常退避重连
      // （服务端暂不可用/协议层拒绝多为可恢复；网络断开 1006 不额外提示）。
      if (code !== undefined && code !== 1000 && code !== 1005 && code !== 1006) {
        console.warn(`[stream] ${describeStreamClose(code)}，准备重连`)
      }
      this.scheduleReconnect()
    })
  }

  /**：二进制帧分流——与最近 header 配对后回调，孤儿丢弃计数；
   *  永不进入 parseStreamFrame / onDelta / onDone。 */
  private handleBinary(data: unknown): void {
    const header = this.pendingAudioHeader
    this.pendingAudioHeader = null
    const isBlob = typeof Blob !== 'undefined' && data instanceof Blob
    if (!(data instanceof ArrayBuffer) && !ArrayBuffer.isView(data) && !isBlob) return
    if (!header) {
      this.orphanBinaryCount += 1
      console.debug(`[stream] 丢弃未配对的音频二进制帧（累计 ${this.orphanBinaryCount}）`)
      return
    }
    const deliver = (bytes: ArrayBuffer): void => {
      if (this.disposed) return
      this.handlers.onAudioBinary?.(header, bytes)
    }
    if (data instanceof ArrayBuffer) {
      deliver(data)
    } else if (ArrayBuffer.isView(data)) {
      deliver(data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength) as ArrayBuffer)
    } else {
      const blob = data as Blob
      this.binaryChain = this.binaryChain
        .then(() => blob.arrayBuffer())
        .then(deliver)
        .catch(() => undefined)
    }
  }

  private scheduleReconnect(): void {
    if (this.disposed) return
    this.setStatus('reconnecting')
    const delay = Math.min(RECONNECT_BASE_DELAY_MS * 2 ** this.attempts, RECONNECT_MAX_DELAY_MS)
    this.attempts += 1
    this.clearTimer()
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      this.connect()
    }, delay)
  }

  /** 下行文本发送（capture 回帧等壳→服务器控制面）；连接非 OPEN 静默丢弃
   * （返回 false——服务端按超时收口，壳侧零重试零排队）。 */
  sendText(text: string): boolean {
    const socket = this.ws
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
    liveStreams.delete(this)
    this.captureEntry = null
    this.clearTimer()
    const socket = this.ws
    this.ws = null
    if (socket && (socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN)) {
      socket.close(1000, 'client disposed') // 主动关闭：disposed 已置位，不触发重连
    }
    this.setStatus('closed')
  }

  private setStatus(status: StreamStatus): void {
    if (!this.disposed || status === 'closed') this.handlers.onStatus?.(status)
  }

  private clearTimer(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
  }
}
