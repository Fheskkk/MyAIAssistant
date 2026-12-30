<script setup lang="ts">
/**
 * ChatView（与 /chat 别名）——对话视图。
 *
 * 单时间线：一个服务端只有一条全局时间线，界面只有一个对话窗口，没有会话列表、
 * 没有新建对话、没有会话切换，客户端不生成、不保存、不提交 session_id。
 * - 挂载即连接 WS /stream（全局唯一桶，广播全部帧），并拉 GET /history 首页（新→旧）；
 * - 上滚触顶以 next_before 游标取更旧一页 prepend + 滚动锚定：
 *   prevTop + (scrollHeight - prevHeight)，视口不跳；锚定后仍处顶阈（短页/顶钳制）
 *   则继续取更旧页，直至离开顶阈或 has_more=false（顶端态复用 history-edge）；
 * - 发送直接 POST /chat（body {text} + client_message_id），增量追加窗底。
 *
 * 数据面（全部为现存端点）：
 * - POST /chat 发送；POST /chat/stop {turn_ref} 停止；
 * - WS /stream：chunk 增量渲染、confirm_request/confirm_result
 *   确认卡（请求帧开卡，终态回执按 proposal_id 收口）、断线重连沿用既有机制；
 * - GET /history：最新页 / 向上翻页 / 锚点定位（消息视图不含 session_id）。
 *
 * UI：双向气泡 + 头像珠（青玉珠/墨玉盘）、渠道徽章、
 * tool-call 内联卡、统一确认卡、斜杠命令弹出（过滤 + 选中回填）、空态建议、
 * 思考中态、复制；不使用未上线的计量数据。
 * 品牌脱敏：人名一律走 stores/brand 通道，不写死。
 *
 * 交互人体工学——数据面/协议面/端点零改动：
 * - 焦点流：挂载自聚焦（无其他焦点占用时）、发送落定回焦（无论成败）、空态 chip
 *   回填 + 聚焦 + 光标置末（不直发）；
 * - 流式滚动跟随态机：following 默认 true，距底 >80px 暂停（浮钮显形 + 新消息计数点，
 *   delta 首帧记 1；确认卡不计）、回底 ≤80px 恢复；自己发言强制跟随；
 *   历史翻页游标与视口锚定公式零改动、不触发浮钮；切窗复位跟随；
 * - 思考中三点呼吸（role=status + aria-live=polite）；消息动作条（hover/focus-within
 *   视觉显隐、DOM 恒在、复制对勾反馈 1.2s）；键盘语义（Enter/Shift+Enter/IME）零漂移。
 *
 * 单窗口连续消息流（UI2）——数据面/端点/滚动面零改动：
 * - 全局时间线单窗：没有日期分隔、没有会话分组、没有会话编号、没有「新建对话」
 *   入口；历史只在同一窗口往上翻，顶端只有一行轻提示；
 * - 搜索跳转：`/?anchor=<event_id>` → 以锚点为页最新端拉一页，定位滚动 + 短暂高亮，
 *   浮钮文案变「回到最新」（清掉锚点参数 → 重拉首页并回底）；
 * - 发送失败：原消息保留并标 sendFailed，操作行给「重试」（同一幂等键，不新插气泡）。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { apiRequest, currentApiBase, joinUrl } from '../api/client'
import { normalizeMessageList, normalizeVoiceAssetMap } from '../api/normalize'
import type { HistoryMessage, VoiceAssetRef } from '../api/normalize'
// 跨端同步：他端发起/断线窗口的服务端历史增量合并（纯函数，单测覆盖）
import { mergeServerHistory } from '../chat/historyMerge'
import {
  confirmStatusLabel,
  confirmStatusText,
  parseConfirmOutcome,
} from '../chat/confirmCard'
import type { ConfirmOutcome, ConfirmStatus } from '../chat/confirmCard'
import {
  intentionNoticeHeading,
  intentionNoticeHorizon,
  intentionNoticeMeta,
} from '../chat/intentionNotice'
import { filterAuthorisedLibraries } from '../chat/libraryAccess'
// 语音输入状态机（composable 抽取——录音面采集/计时/编码/上传全在此）
import { useVoiceInput } from '../composables/useVoiceInput'
import { IMAGE_ACCEPT, useImageUpload } from '../composables/useImageUpload'
// 实时语音：上行 WS 流式识别会话（AudioWorklet 可用时的主路；整段 /audio 路径保留）
import { audioWorkletSupported } from '../composables/useAudioCapture'
import { useVoiceSession } from '../composables/useVoiceSession'
import ErrorBanner from '../components/ErrorBanner.vue'
import ModelSetupBanner from '../components/ModelSetupBanner.vue'
import AuthedImage from '../components/AuthedImage.vue'
import SaveToGalleryButton from '../components/gallery/SaveToGalleryButton.vue'
import RunStopButton from '../components/RunStopButton.vue'
import BackgroundTaskPanel from '../components/BackgroundTaskPanel.vue'
import { useRunControl } from '../composables/useRunControl'
import { assetPreviewUrl, closeAssetPreview, openAssetPreview } from '../composables/useAuthenticatedAssets'
import { avatars, brand } from '../stores/brand'
// 连接档案代次 + 按 profile_id:server_id 隔离的草稿
import { connectionEpoch } from '../stores/connection'
// 「模型未配置」状态：挂载/切连接/WS 重连后重拉；缺对话模型时拦发送（不拦向量/重排/识图）
import {
  chatModelMissing,
  refreshSetupStatus,
  setupStatus,
  startSetupStatusWatch,
} from '../stores/setupStatus'
import {
  MODEL_NOT_CONFIGURED_TEXT,
  isModelNotConfiguredError,
  modelNotConfiguredReason,
} from '../api/setupStatus'
import { setTimelineTotal } from '../stores/messageSearch'
import { readScopedState, writeScopedState } from '../stores/scopedState'
// 形象状态联动：connectStream 包裹 + 发送/失败回调（不改动既有回调体与分支结构）
import { notifyCompanionFailed, notifyCompanionSent, withCompanionHooks } from '../stores/companion'
// 唇形包络链挂载/归位（播放发起处 + 播放失败 catch 面）
import {
  attachVoiceEnvelope,
  detachVoiceEnvelope,
  playVoiceAsset,
  playVoiceAssets,
  voiceAutoplay,
} from '../stores/voice'
// asr_partial 回显 store（下行帧写入；该会话随后 chunk 流到达即清空）
import { asrPartial, clearAsrPartial, setAsrPartial } from '../stores/voice'
// 流式音频队列（audio_chunk + 二进制 → Web Audio 排队即播；留档 audio 帧只挂回放条）
import {
  attachQueueEnvelope,
  audioBlocked,
  clearAudioQueue,
  confirmInterrupt,
  currentSpeechId,
  enqueuePcm,
  interruptPending,
  interruptPlayback,
  isPlaying,
  markSpeechDone,
  onPlaybackIdle,
  resumeAudioPlayback,
  wasStreamed,
} from '../stores/voice'
import VoiceInterruptButton from '../components/VoiceInterruptButton.vue'
import { StreamConnection } from '../ws/stream'
import type {
  AudioChunkHeader,
  AudioDoneEvent,
  AudioFrameEvent,
  CitationDto,
  CommandFrameEvent,
  ConfirmRequestEvent,
  ConfirmResultEvent,
  IntentionNoticeEvent,
  RunStateEvent,
  StreamStatus,
  ToolResultFrameEvent,
  UserActivityEvent,
  UserMessageEvent,
} from '../ws/stream'
import {
  isNewUserMessage,
  subscribeOverlayConversationChanged,
} from '../overlay/conversation-bridge'
import type { OverlayConversationChange } from '../overlay/conversation-bridge'

interface ToolCallEntry {
  id: string
  tool_name: string
  args: string
  /** 展开态（参数区显隐 + aria-expanded——点击头部/卡片切换） */
  open: boolean
  /**tool_result 资产帧携带的生成资产（ast_ 前缀）——卡内缩略图，零资产键缺席 */
  assets?: string[]
}

interface InteractiveEntry {
  confirm_id: string
  /** 服务端提案 id（确认流配对键）；缺省回退 confirm_id */
  proposalId?: string
  title: string
  body: string
  options: string[]
  /** '' = 待确认；其余 = 服务端回执终态（提交时不乐观置位，等回执） */
  status: '' | ConfirmStatus
  resultText: string
  /** 已提交但还没收到终态（HTTP 响应无 confirm 且 WS 未回帧）：可再次提交（幂等） */
  submitted?: boolean
  /** 提交中（防重复点击） */
  busy?: boolean
}

interface ChatEntry {
  id: number
  role: 'user' | 'assistant' | 'system'
  content: string
  timestamp: string
  channel?: string
  streaming?: boolean
  toolCalls?: ToolCallEntry[]
  interactive?: InteractiveEntry
  /**安排变更通知卡片（intention_notice 帧：AI 添加/取消安排落账后的结果提示） */
  intentionNotice?: IntentionNoticeEvent
  /** wire event_id（历史条目才有；/history/voice 资产映射的关联键） */
  eventId?: string
  /** 本轮语音资产（live audio 帧 / history 回放映射）；一句一资产，组内按 seq 升序 */
  audioAssets?: VoiceAssetRef[]
  /** 首个资产挂载即自动播放（仅未流式播放过的 live 帧；history 恒 false） */
  audioAutoplay?: boolean
  /**历史语音消息的资产引用（assets 非空 → 「🎤 语音」占位条回听） */
  assets?: string[]
  /**资产种类（"image" → assets 逐条认证图片气泡；缺省 = 语音占位条） */
  assetKind?: string
  /**本轮知识引用（citations 帧挂当前 assistant 条目；与正文分离） */
  citations?: CitationDto[]
  /**指令结果回显（command 帧） */
  command?: { name: string; args: Record<string, unknown> }
  /**流式语音轮的本地乐观用户条（无 event_id）；服务端 user_message 投影到达时被替换 */
  voiceOptimistic?: boolean
  /**发送幂等键（本地乐观条）：历史快照按此配对升级为已提交条目（跨端同步） */
  clientMessageId?: string
  /**未完成回复标记：被停止或流式中断后按已展示文字落账的
   *  回复；来自 /history 的 incomplete:true，刷新后仍在。 */
  incomplete?: boolean
  /**停止/中断后等待服务端快照对账的占位气泡（不再流式、不显示光标，但仍是权威
   *  回复原地升级的目标）；值 = 标记时刻的快照序号，见 refreshSessionHistory。 */
  awaitingReconcile?: number
  /**本地流式完成、尚无 event_id 的回复（正常完成）：只按位置配对（快照里的用户消息
   *  之后的第一条回复）原地升级，不按时间戳顶替无关消息。 */
  localReply?: boolean
  /**发送失败标记（用户条）：非空 = 该条没发出去，操作行给「重试」，
   *  值即失败原因（悬停可看完整信息）。重试沿用同一条消息与幂等键。 */
  sendFailed?: string
}

const route = useRoute()
const router = useRouter()

const transcript = ref<ChatEntry[]>([])
const inputText = ref(readScopedState('chatDraft'))
const sending = ref(false)
// 知识库范围（可选；空 = 不限定，让 AI 自己找）。接口缺席/失败 = 选择器隐藏，聊天照常。
interface KnowledgeLibrary {
  library_id: string
  name: string
  description?: string
  ai_access?: boolean
}
const knowledgeLibraries = ref<KnowledgeLibrary[]>([])
const libraryId = ref('')
/** 选中某个库时在下拉下方显示它的一句说明（空 = 不显示）。 */
const selectedLibraryDescription = computed(() => {
  const lib = knowledgeLibraries.value.find((item) => item.library_id === libraryId.value)
  return (lib?.description || '').trim()
})

async function loadKnowledgeLibraries(): Promise<void> {
  try {
    const body = await apiRequest<{ libraries?: KnowledgeLibrary[] }>(
      'GET', 'knowledge/libraries')
    const all = Array.isArray(body?.libraries) ? body.libraries : []
    knowledgeLibraries.value = filterAuthorisedLibraries(all)
  } catch {
    knowledgeLibraries.value = []
    libraryId.value = ''
  }
}
// 运行停止状态机（accepted ≠ stopped；终态只认 run_state 帧）
const {
  phase: runPhase,
  active: runActive,
  turnRef: runControlTurnRef,
  stop: stopActiveRun,
  stopError,
  begin: beginRun,
  finish: finishRun,
  reset: resetRun,
} = useRunControl((payload) => apiRequest('POST', 'chat/stop', payload))
const composing = ref(false)
const error = ref('')
/** 缺对话模型时的就地说明：绑定停用给具体原因，其余保持通用文案。 */
const chatBlockedText = computed(() => {
  const status = setupStatus.value
  if (!status || status.ready !== false) return '先在设置中配置对话模型，再发送消息。'
  const item = status.missing.find((entry) => entry.role === 'chat')
    ?? status.items.chat
    ?? null
  if (item && (item.code === 'provider_disabled' || item.code === 'model_disabled')) {
    const reason = item.reason || '绑定的渠道或模型已停用'
    return `${reason}，先在设置中启用或改绑其他模型，再发送消息。`
  }
  return '先在设置中配置对话模型，再发送消息。'
})
const historyError = ref('')
const streamStatus = ref<StreamStatus>('closed')
const transcriptEl = ref<HTMLElement | null>(null)
const inputEl = ref<HTMLTextAreaElement | null>(null)
const hasAssistantReplied = ref(false)
const showSlashPopover = ref(false)

// ── 滚动跟随态机（替代「每个 delta 无条件滚底」）──
/** 跟随中：delta/确认卡到达滚底；false = 用户上滚暂停（浮钮显形） */
const following = ref(true)
/** 暂停期到达的新 assistant 消息计数（浮钮计数点；恢复跟随/切窗归零消点） */
const newMsgCount = ref(0)
/** 已计过数的流式消息 id（delta 首帧记 1——同消息后续 delta 不递增） */
let countedEntryId = 0
/** 等待助手首帧（POST 落定后到首个 assistant 帧之间的窗）：思考中态在此窗口保持可见
 *  （「首个 delta 到达即消」——若只绑 sending，POST 落定到首帧之间指示消失） */
const awaitingReply = ref(false)
/** 复制反馈中的消息 id（对勾「已复制」1.2s 还原） */
const copiedId = ref<number | null>(null)
let copyFeedbackTimer: ReturnType<typeof setTimeout> | null = null
/** 发送落定回焦延迟（ms，约两帧）：回焦落在发送引发的渲染/滚动收尾之后，
 *  避免与在途更新争抢焦点（POST /chat 落定——无论成败——焦点回输入框） */
const SEND_REFocus_DELAY_MS = 32
let sendRefocusTimer: ReturnType<typeof setTimeout> | null = null

// 统一历史游标：唯一 wire 参数 before / 唯一字段 next_before（(ts,event_id) 位置游标）
const HISTORY_PAGE_SIZE = 50
// 对账快照取最新一页（上限 200）：断线/他端消息补齐，不用于向上翻页
const SESSION_SNAPSHOT_LIMIT = 200
const loadingMore = ref(false)
const noMore = ref(false)

/** 一页的游标：next = 上页 next_before（不透明串，原样回传）。 */
interface HistoryCursor {
  next: string
}

function emptyCursor(): HistoryCursor {
  return { next: '' }
}

const globalCursor = ref<HistoryCursor>(emptyCursor())

/** GET /history 信封（next_before 为唯一游标；null/缺席 = 没有更旧页） */
interface GlobalHistoryPage {
  messages?: unknown
  has_more?: boolean
  next_before?: string | null
  /** 时间线 message 总数（与分页无关） */
  total?: number
  /** 本页之上是否还有更新的消息（锚点跳转/翻页为 true；首页 false） */
  has_newer?: boolean
}

function pageCursor(page: GlobalHistoryPage): HistoryCursor {
  return { next: typeof page.next_before === 'string' ? page.next_before : '' }
}

/** 历史路径：缺游标 = 最新一页；带游标 = 严格更旧一页（before 原样回传）。 */
function historyPath(limit: number, cursor?: HistoryCursor): string {
  if (cursor?.next) {
    return `history?limit=${limit}&before=${encodeURIComponent(cursor.next)}`
  }
  return `history?limit=${limit}`
}

let connection: StreamConnection | null = null
let entrySeq = 0

/** 已自动播放过的资产（audio 元素重渲染不重复 play——同 asset 一次） */
const playedAssets = new Set<string>()

/** audio 元素挂载回调（函数 ref）：自动播放开 → play()，拒绝/失败静默
 *  （浏览器自动播放策略拦截——播放条照常渲染 + 不报错）。
 *  播放发起处挂载唇形包络链（attach——AudioContext 惰性创建，失败静默
 *  缺席），播放失败两支 catch 面归位断开（detach——setMouth(0) + 链路断开） */
function onAudioEl(el: unknown, audio: VoiceAssetRef, autoplay = true): void {
  if (!autoplay || !el || !voiceAutoplay.value || playedAssets.has(audio.assetId)) return
  playedAssets.add(audio.assetId)
  const media = el as HTMLMediaElement
  if (typeof media.play !== 'function') return
  attachVoiceEnvelope(media)
  try {
    Promise.resolve(media.play()).catch(() => {
      /* 自动播放被策略拦截：播放条照常渲染，不报错 */
      detachVoiceEnvelope(media)
    })
  } catch {
    /* 同上（同步抛出形态兜底） */
    detachVoiceEnvelope(media)
  }
}

/** 资产 URL 统一经 API base 派生（Tauri 壳内裸 /assets 会落到壳自身 origin）。 */
function assetSrc(assetId: string): string {
  return joinUrl(currentApiBase(), `assets/${encodeURIComponent(assetId)}`)
}

function nextEntryId(): number {
  entrySeq += 1
  return entrySeq
}

/** 搜索跳转锚点（`/?anchor=<event_id>`）：存在时窗口以该页定位并高亮 */
const routeAnchor = computed(() => {
  const value = route.query.anchor
  const anchor = Array.isArray(value) ? value[0] : value
  return typeof anchor === 'string' ? anchor.trim() : ''
})

const statusNotice = computed(() => {
  switch (streamStatus.value) {
    case 'connecting':
      return '正在建立连接…'
    case 'reconnecting':
      return '连接已断开，正在自动重连…'
    default:
      return ''
  }
})

/** 思考中态：发送在途且 assistant 尚未应答、POST 落定后助手首帧未至（awaitingReply
 *  窗——「首个 delta 到达即消」，指示在等待全程持续可见）、
 *  或流式气泡已建但还无内容 */
const thinking = computed(() => {
  if (sending.value || awaitingReply.value) return !hasAssistantReplied.value
  const last = transcript.value[transcript.value.length - 1]
  return !!last && last.role === 'assistant' && last.streaming === true && !last.content && !last.toolCalls?.length
})

const visibleEntries = computed(() =>
  transcript.value.filter(
    (m) =>
      m.content ||
      m.interactive ||
      m.intentionNotice ||
      (m.toolCalls && m.toolCalls.length) ||
      (m.audioAssets && m.audioAssets.length) ||
      (m.assets && m.assets.length),
  ),
)

// ── 单窗口连续消息流（UI2）──
// 单时间线窗渲染一套平铺消息流：没有日期分隔、没有会话分组、
// 没有会话编号——历史只在同一窗口往上翻（单时间线：没有会话归属字段）。

/** 搜索跳转过的窗（浮钮文案切换为「回到最新」；回到最新页后复位） */
const jumpedAway = ref(false)
/** 当前窗口之上是否还有更新的消息（服务端 has_newer 或锚点态收到新消息） */
const hasNewer = ref(false)
/** 锚点态跳过实时/快照合并后记下「有新消息」，驱动回到最新提示与计数 */
const unseenNewer = ref(false)
/** 浮钮要不要变成「回到最新」：跳转旧消息且之上确有更新，或锚点态跳过合并后
 *  收到了新消息；普通上滚仍是「回到底部」（重拉会丢掉已加载的更早分页）。 */
const canReturnLatest = computed(() =>
  (jumpedAway.value && hasNewer.value) || unseenNewer.value)
/** 锚点旧页态：只有搜索跳转（jumpToAnchor）让窗口离开最新页。
 *  此态下最新快照与实时 delta 都不能追加到旧页尾部（否则出现旧页+断档+最新拼接），
 *  只提示有新消息，由「回到最新」显式重拉首页。
 *  普通上滑翻页后窗口底部仍是最新页，hasNewer 只驱动提示，不代表窗口脱离最新页。 */
function isAnchorView(): boolean {
  return jumpedAway.value
}
let skippedDeltaNoted = false
function noteNewContent(count = 1, additive = true): void {
  hasNewer.value = true
  unseenNewer.value = true
  newMsgCount.value = additive
    ? newMsgCount.value + count
    : Math.max(newMsgCount.value, count)
}
/** URL 里的锚点参数即将被清掉，且首页已由调用方重拉——watcher 不要重复拉一次 */
let suppressAnchorReset = false
/** 短暂高亮的目标消息（搜索跳转后约 2s 自动去掉） */
const highlightEventId = ref('')
let highlightTimer: ReturnType<typeof setTimeout> | null = null
const HIGHLIGHT_MS = 2200

// ── 斜杠命令（执行面按数据面原则收缩——缺席端点只提示不调用）──
const slashCommands = [
  { cmd: '/continue', desc: '回到当前对话时间线', example: '/continue' },
  { cmd: '/remember', desc: '添加长期偏好（暂未开放）', example: '/remember 安全 > 效率' },
  { cmd: '/ingest-status', desc: '查看摄取状态与最近一轮报告', example: '/ingest-status' },
  { cmd: '/model', desc: '切换 Chat 模型（全局生效）', example: '/model p/unit-model' },
  { cmd: '/soul', desc: '查看灵魂层', example: '/soul' },
]

const filteredSlashCommands = computed(() =>
  slashCommands.filter((sc) => sc.cmd.startsWith(inputText.value)),
)

const suggestions = [
  '帮我写一篇关于人工智能的文章',
  '解释一下量子计算的基本原理',
  '用 Python 实现一个快速排序算法',
  '给我推荐几本科幻小说',
]

// ── 渲染辅助 ──

function renderMarkdown(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\n/g, '<br>')
}

/** 完整日期（消息操作行时间的悬停提示；含年月日与时分） */
function formatFullDate(ts?: string | null): string {
  if (!ts) return ''
  const d = new Date(ts)
  if (isNaN(d.getTime())) return ''
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

/** 操作行时间：始终只显示 HH:MM（完整日期放在 title/aria-label） */
function formatClock(ts?: string | null): string {
  if (!ts) return ''
  const d = new Date(ts)
  if (isNaN(d.getTime())) return ''
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}`
}

/** 生成本地 ISO 时间串（与后端一致；不用 toISOString——它是 UTC 会差一个时区） */
function nowISO(): string {
  const d = new Date()
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

// ── 转写维护 ──

/** 距底阈（px）：> 暂停跟随，≤ 恢复 */
const FOLLOW_BOTTOM_THRESHOLD = 80

/** 距底距离测量缝（跟随态机唯一测量入口，集中成可观察函数）：jsdom 无布局面
 *  scrollHeight/clientHeight 恒 0 → 恒判「在底」（following 恒 true）；
 *  测试以实例桩（Object.defineProperty 覆盖 scrollHeight/clientHeight/scrollTop）
 *  接管此读面 + scroll 事件直驱——阈值判定不写死在难注入的闭包里 */
function distanceFromBottom(el: HTMLElement): number {
  return el.scrollHeight - el.scrollTop - el.clientHeight
}

/** 恢复跟随（回底/点击浮钮/切窗/自己发言共用）：复位态 + 计数归零消点 */
function restoreFollow(): void {
  following.value = true
  newMsgCount.value = 0
  countedEntryId = 0
}

async function scrollToBottom(): Promise<void> {
  await nextTick()
  const el = transcriptEl.value
  if (el) el.scrollTop = el.scrollHeight
}

function ensureAssistantEntry(): ChatEntry {
  const last = transcript.value[transcript.value.length - 1]
  if (last && last.role === 'assistant' && last.streaming) return last
  const entry: ChatEntry = { id: nextEntryId(), role: 'assistant', content: '', timestamp: nowISO(), channel: 'web', streaming: true }
  transcript.value.push(entry)
  return entry
}

function handleDelta(delta: string): void {
  hasAssistantReplied.value = true
  awaitingReply.value = false
  const entry = ensureAssistantEntry()
  entry.content += delta
  if (following.value) {
    void scrollToBottom()
  } else if (entry.id !== countedEntryId) {
    // 暂停期不拽底，仅计新消息（delta 首帧记 1——同消息后续 delta 不递增）
    countedEntryId = entry.id
    newMsgCount.value += 1
  }
}

/**tool_result 资产帧 → 对应工具卡挂缩略图（按 call_id 倒序找卡；
 *  找不到 = 当前助手条目补一张卡——服务端不推工具开始帧，资产帧自带工具名） */
function handleToolResult(event: ToolResultFrameEvent): void {
  if (isAnchorView()) {
    noteNewContent(1)
    return
  }
  hasAssistantReplied.value = true
  awaitingReply.value = false
  for (let i = transcript.value.length - 1; i >= 0; i -= 1) {
    const card = transcript.value[i].toolCalls?.find((tc) => event.callId && tc.id === event.callId)
    if (card) {
      card.assets = [...event.assets]
      if (following.value) void scrollToBottom()
      return
    }
  }
  const entry = ensureAssistantEntry()
  if (!entry.toolCalls) entry.toolCalls = []
  entry.toolCalls.push({
    id: event.callId || `tool_${entry.toolCalls.length}`,
    tool_name: event.toolName,
    args: '{}',
    open: false,
    assets: [...event.assets],
  })
  if (following.value) void scrollToBottom()
}

/** audio 附加帧 → 归入当前 assistant 条目的语音资产组（一句一资产，组内按 seq
 *  排序）。该句已经流式播放过 = 不自动播放（防重复出声）；未流式播放过则由首个
 *  资产在元素挂载时播（onAudioEl）。文本气泡不受影响——文本第一交付。 */
function handleAudio(event: AudioFrameEvent): void {
  if (isAnchorView()) {
    noteNewContent(1)
    return
  }
  const streamed = wasStreamed(event.speechId, event.seq)
  if (streamed) playedAssets.add(event.assetId)
  hasAssistantReplied.value = true
  awaitingReply.value = false
  // 同轮句级资产归入当前 assistant 条目的一个回放组。
  const entry = ensureAssistantEntry()
  const first = !entry.audioAssets || entry.audioAssets.length === 0
  const asset: VoiceAssetRef = { assetId: event.assetId, format: event.format, speechId: event.speechId }
  if (typeof event.seq === 'number') asset.seq = event.seq
  entry.audioAssets = [...(entry.audioAssets || []), asset].sort(
    (a, b) => (a.seq ?? 0) - (b.seq ?? 0),
  )
  if (first) entry.audioAutoplay = !streamed
  if (following.value) void scrollToBottom()
}

/** 语音回放（组内全部资产按 seq 顺序；历史组/ composer 按钮共用） */
function replayEntryAudio(entry: ChatEntry | null | undefined): void {
  const assets = entry?.audioAssets || []
  if (!assets.length) return
  void playVoiceAssets(assets.map((asset) => asset.assetId))
}

/** 最近一条带语音资产的 assistant 消息（composer 回放按钮可用性/目标） */
const lastVoiceEntry = computed<ChatEntry | null>(() => {
  for (let i = transcript.value.length - 1; i >= 0; i -= 1) {
    const entry = transcript.value[i]
    if (entry.role === 'assistant' && entry.audioAssets?.length) return entry
  }
  return null
})

/**二进制 PCM 块（socket 层已与 header 配对）→ 队列排程；文本气泡零触达 */
function handleAudioBinary(header: AudioChunkHeader, bytes: ArrayBuffer): void {
  if (!voiceAutoplay.value) return // 自动播放关 = 不实时出声（留档帧仍挂回放条）
  enqueuePcm(header, bytes)
  voicePlaying.value = isPlaying()
}

/**在播状态（插话入口可见性；队列自然排空经 onPlaybackIdle 复位） */
const voicePlaying = ref(false)
const unsubscribeVoiceIdle = onPlaybackIdle(() => {
  voicePlaying.value = false
})

/**服务端确认打断 → 本地清场 + 清除待确认态（本地 VAD 已清过同一轮时幂等）。
 *  文本流不受影响。 */
function handleUserActivity(event: UserActivityEvent): void {
  interruptPlayback(event.interruptedSpeechId)
  confirmInterrupt(event.interruptedSpeechId, event.generation)
  voicePlaying.value = false
}

/** UI 插话入口：本地立即静音 → 下行 interrupt（服务端取消 LLM/TTS/上行）。
 *  新语音代次由服务端在取消被接受后分配；确认前按钮显示「打断中…」。 */
function onInterruptSpeech(): void {
  const speechId = currentSpeechId()
  interruptPlayback(speechId)
  voicePlaying.value = false
  connection?.sendText(JSON.stringify(
    speechId
      ? { type: 'interrupt', speech_id: speechId }
      : { type: 'interrupt' },
  ))
}

/**实时语音 final 的用户消息投影（服务端已落账）→ 本地上屏；eventId 去重。
 *  与流式语音轮的「首 chunk 补条」互斥：投影到达即清 pending/partial。 */
function handleUserMessage(event: UserMessageEvent): void {
  voiceStreamPending = false
  clearAsrPartial()
  if (isAnchorView()) {
    noteNewContent(1)
    return
  }
  // 投影是权威事实：先摘掉本窗语音轮可能已补的乐观条（首 chunk 早于投影的窄竞态）
  const optimistic = transcript.value.findIndex((entry) => entry.voiceOptimistic)
  if (optimistic >= 0) transcript.value.splice(optimistic, 1)
  if (!isNewUserMessage(transcript.value, event.eventId)) return
  restoreFollow()
  transcript.value.push({
    id: nextEntryId(),
    role: 'user',
    content: event.content,
    timestamp: event.ts || nowISO(),
    channel: 'web',
    eventId: event.eventId,
    assets: event.assets.length ? event.assets : undefined,
  })
  void scrollToBottom()
}

/**自动收尾的空回合已被服务端丢弃：零消息零回复，清掉待补用户条标记即可 */
function handleAsrDiscarded(): void {
  voiceStreamPending = false
  clearAsrPartial()
}

/**audio_done = 该句权威结束（非回合收尾——不动 streaming 态） */
function handleAudioDone(event: AudioDoneEvent): void {
  markSpeechDone(event.speechId, event.seq)
  voicePlaying.value = isPlaying()
}

/** confirm_request → 开一张待确认卡。同一 proposal_id 重复下发（首连缓冲回放）
 *  不重复开卡：已有卡片原样保留。 */
function handleConfirmRequest(event: ConfirmRequestEvent): void {
  hasAssistantReplied.value = true
  awaitingReply.value = false
  const confirmId = event.id || `confirm_${transcript.value.length}`
  const proposalId = event.proposalId || confirmId
  if (transcript.value.some((entry) => entry.interactive
    && (entry.interactive.proposalId === proposalId || entry.interactive.confirm_id === confirmId))) {
    return
  }
  transcript.value.push({
    id: nextEntryId(),
    role: 'assistant',
    content: '',
    timestamp: nowISO(),
    channel: 'web',
    interactive: {
      confirm_id: confirmId,
      proposalId,
      title: event.title || '请确认',
      body: event.question,
      options: event.options,
      status: '',
      resultText: '',
    },
  })
  if (following.value) void scrollToBottom()
}

/** 终态写卡：状态与文案只来自服务端（WS 回执或 POST 响应），后者覆盖先到。 */
function applyConfirmOutcome(interactive: InteractiveEntry, outcome: ConfirmOutcome): void {
  interactive.status = outcome.status
  interactive.resultText = confirmStatusText(outcome.status, outcome.message)
  interactive.submitted = true
  interactive.busy = false
}

/** confirm_result → 按 proposal_id 找到卡片并写终态（幂等；找不到卡片说明
 *  不是本窗发起的提案，静默忽略——不回放历史确认）。 */
function handleConfirmResult(event: ConfirmResultEvent): void {
  for (let i = transcript.value.length - 1; i >= 0; i -= 1) {
    const interactive = transcript.value[i].interactive
    if (!interactive) continue
    if (interactive.proposalId !== event.proposalId && interactive.confirm_id !== event.id) continue
    applyConfirmOutcome(interactive, event)
    return
  }
}

/** intention_notice → 加一张安排变更通知卡片（同一意图同一动作重复到达不重复开卡）。 */
function handleIntentionNotice(event: IntentionNoticeEvent): void {
  hasAssistantReplied.value = true
  awaitingReply.value = false
  const duplicate = transcript.value.some((entry) => entry.intentionNotice
    && entry.intentionNotice.intentionId === event.intentionId
    && entry.intentionNotice.action === event.action)
  if (duplicate) return
  transcript.value.push({
    id: nextEntryId(),
    role: 'system',
    content: '',
    timestamp: nowISO(),
    channel: 'web',
    intentionNotice: { ...event },
  })
  if (following.value) void scrollToBottom()
}

/** 确认卡状态徽标（'' = 待确认，其余为服务端终态）。 */
function confirmBadge(interactive: InteractiveEntry): string {
  return interactive.status ? confirmStatusLabel(interactive.status) : '待确认'
}

/** 确认卡图标（沿用既有符号族，不引入图形资源）。 */
function confirmIcon(interactive: InteractiveEntry): string {
  if (!interactive.status) return '!'
  if (interactive.status === 'executed') return '✓'
  if (interactive.status === 'rejected') return '×'
  return '!'
}

/** command 帧 → 指令结果条目（命令不产对话 delta）。
 *  指令帧只作文本回显，不渲染确认控件、不发出 interactive_action。 */
function handleCommand(event: CommandFrameEvent): void {
  hasAssistantReplied.value = true
  awaitingReply.value = false
  const args = event.args || {}
  const entry: ChatEntry = {
    id: nextEntryId(),
    role: 'assistant',
    content: event.summary,
    timestamp: nowISO(),
    channel: 'web',
    command: { name: event.name, args },
  }
  transcript.value.push(entry)
  if (following.value) void scrollToBottom()
}

function handleDone(): void {
  voiceStreamPending = false //：收尾帧即本轮结束，待上屏标志不跨轮残留
  if (isAnchorView()) {
    // 锚点旧页不追加实时气泡，也不把旧页末尾误标成本地完成回复
    void refreshGlobalTotal()
    return
  }
  const last = transcript.value[transcript.value.length - 1]
  if (last && last.role === 'assistant') {
    // 本地流式拼出的回复尚无 event_id：标成本地完成回复，快照到达时按位置配对
    // （用户消息之后的第一条回复）原地升级，避免被当作新消息重复追加。
    if (!last.eventId && last.awaitingReconcile === undefined) last.localReply = true
    last.streaming = false
  }
  // accepted ≠ stopped：取消轮保持「已停止」态，不被 done 帧改写成 completed
  if (runPhase.value === 'running' || runPhase.value === 'stopping') finishRun('completed')
  // 助手回复落账后总分随之变化：重拉一次计数（轻量，失败静默）
  void refreshGlobalTotal()
}

/** run_state：内核在 turn_execution 落账后下发的真实终态（非收尾元数据帧）。
 *  单时间线：不按 session_id 过滤——所有连接看到同一段流。 */
function handleRunState(event: RunStateEvent): void {
  if (event.turnRef && runControlTurnRef.value && event.turnRef !== runControlTurnRef.value) return
  finishRun(event.state, event.turnRef)
  if (event.state === 'completed' || event.state === 'failed' || event.state === 'cancelled') {
    // 接力允许本轮无可见回复：真实终态到达即退出等待，不创建空气泡。
    awaitingReply.value = false
    sending.value = false
    const last = transcript.value[transcript.value.length - 1]
    if (last && last.role === 'assistant' && !isAnchorView()) {
      // 被停止/中断的一轮可能已按「未完成回复」落账（incomplete:true）；正常完成的一轮
      // 也还只有本地流式文本、没有 event_id：占位气泡不再流式（没有光标），标成
      // 「待对账」，是 mergeServerHistory 原地升级的目标。待对账只由权威快照解除：
      // 快照里有这一轮回复就原地替换；停止之后才发出的成功快照里仍没有，才收口为普通气泡。
      if (!last.eventId) {
        if (event.state === 'cancelled' || event.state === 'failed') {
          last.awaitingReconcile = historyFetchSeq
        } else {
          last.localReply = true
        }
      }
      last.streaming = false
    }
  }
  if (event.state === 'cancelled') clearAsrPartial()
  if (event.state === 'cancelled' || event.state === 'failed') void requestHistoryRefreshNow()
}

/** 停止按钮：只发请求；「已停止」由 run_state(cancelled) 确认后显示。
 *  单时间线下按 turn_ref 停止当前轮（任一连接可停）；本窗未记录 turn_ref 时
 *  取最近一条已落账用户消息的 event_id（它就是该轮的 turn_ref）。 */
function activeTurnRef(): string {
  if (runControlTurnRef.value) return runControlTurnRef.value
  for (let index = transcript.value.length - 1; index >= 0; index -= 1) {
    const entry = transcript.value[index]
    if (entry.role === 'user' && entry.eventId) return entry.eventId
    if (entry.role === 'assistant' && entry.eventId) break
  }
  return ''
}

async function onStopRun(): Promise<void> {
  let ref = activeTurnRef()
  if (!ref) {
    // 他端回合的快照可能还没到：先同步一次最新快照再取 turn_ref，避免静默失败
    await requestHistoryRefreshNow()
    ref = activeTurnRef()
  }
  if (!ref) {
    error.value = '没有可停止的运行：正在同步最新消息，请稍后重试'
    return
  }
  await stopActiveRun(ref)
}

/** citations 帧 → 当前 assistant 条目的引用条（与正文分离）。
 *  空数组/零合法条目 = 零引用条（不建空容器）；引用先于 done 到达时挂流式条目。 */
function handleCitations(citations: CitationDto[]): void {
  if (isAnchorView()) {
    noteNewContent(1)
    return
  }
  if (!citations || citations.length === 0) return
  const entry = ensureAssistantEntry()
  entry.citations = [...citations]
  if (following.value) void scrollToBottom()
}

let previousStreamStatus: StreamStatus = 'closed'

function handleStatus(status: StreamStatus): void {
  const previous = previousStreamStatus
  previousStreamStatus = status
  streamStatus.value = status
  // 断线恢复（reconnecting → open）：WS 不重放，用服务端快照补齐断线窗口
  if (status === 'open' && previous === 'reconnecting') {
    requestHistoryRefresh()
    // 重连后模型配置可能已变（服务端刚装好模型/改了渠道）：重拉一次状态
    void refreshSetupStatus()
  }
}

/** 全局下行连接：单时间线只有一条 `/stream`（全部连接同桶广播）。
 *  挂载即连接（先于首条 /chat 入队，后端首连缓冲兜底握手窗）；重复调用零动作，
 *  断线重连由 StreamConnection 自带退避处理。 */
function connectStream(): void {
  if (connection) return
  attachQueueEnvelope() // 口型从队列输出节点取（只登记意愿，零播放零创建）
  // handlers 以 withCompanionHooks 包一层——状态联动（speaking/idle/error 驱动 +
  // clean close 复位 idle），六键原样透传，既有回调逻辑零改动
  connection = new StreamConnection(
    withCompanionHooks({
      onDelta: handleStreamDelta,
      onDone: handleDone,
      onStatus: handleStatus,
      onConfirmRequest: handleConfirmRequest,
      onConfirmResult: handleConfirmResult,
      onAudio: handleAudio,
      onToolResult: handleToolResult,
      onAudioBinary: handleAudioBinary,
      onAudioDone: handleAudioDone,
      onAsrPartial: handleAsrPartial, // ：识别中间结果 → 输入区回显
      onUserMessage: handleUserMessage, // ：实时语音 final 用户消息投影
      onAsrDiscarded: handleAsrDiscarded, // ：自动收尾空回合丢弃（零消息零回复）
      onUserActivity: handleUserActivity, // ：打断确认 → 清场
      onCitations: handleCitations, // 引用帧 → 当前回答引用条
      onCommand: handleCommand, // 指令结果帧 → 命令回显 + 遗忘提案卡
      onRunState: handleRunState, // 真实运行终态（已停止只认它）
      onSpeechNotice: handleSpeechNotice, // 语音播报失败原因（非收尾通知，不改对话状态）
      onIntentionNotice: handleIntentionNotice, // 安排变更通知卡片（添加/取消安排落账后的提示）
    }),
  )
  connection.connect()
}

// ── 语音输入：麦克风 + 录音浮层 + 前端 WAV 编码点亮 POST /audio ──

/** 录音面状态机（采集/计时/编码/上传全在 composable——ChatView 只承接锚点与浮层）。
 *  单时间线：直接 POST /audio（multipart 仅 file），不提交会话身份。 */
const voice = useVoiceInput({
  // 转写消息现身 = POST /audio 200 响应体 server truth 本地追加——
  // content 逐字用响应体（含 transcribed=false 的 "(语音)" 占位直出，前端零臆造零改写），
  // 条目形态与文本流乐观追加同构（sendText 同款）；assistant 回复仍走 chunk 既有面。
  // 后端 web WS 推帧点穷举仅 chunk/emotion/audio，无 user 投影帧——WS 解析面零新增。
  onTranscribed: async (content, eventId) => {
    // 锚点旧页先回到最新，避免新上传落进旧页断档；已由最新页带出的同一 event_id 不重复插条
    await ensureLatestWindow()
    restoreFollow()
    if (eventId && transcript.value.some((entry) => entry.eventId === eventId)) {
      void refreshGlobalTotal()
      await scrollToBottom()
      return
    }
    transcript.value.push({
      id: nextEntryId(), role: 'user', content, timestamp: nowISO(), channel: 'web',
      eventId: eventId || undefined,
    })
    await scrollToBottom()
    // 上传落账后拉快照：带 event_id 去重并收口后续回复
    void requestHistoryRefreshNow()
  },
  // 丢弃/取消焦点回输入框（与 scheduleSendRefocus 同款）
  onRefocus: () => inputEl.value?.focus(),
  // 识别失败不存废录音、不塞 (语音)，直接拿具体原因上屏
  discardOnAsrFailure: true,
})
// 解构承接（setup 顶层 ref 自动解包——模板 voiceState 等直接可用；动作面留 voice.* 调用）
const {
  state: voiceState,
  elapsedLabel: voiceElapsed,
  overlayVisible: voiceOverlayVisible,
  overlayMounted: voiceOverlayMounted,
  overlayFace: voiceOverlayFace,
  degraded: voiceDegraded,
  inlineError: voiceInlineError,
  errorKind: voiceErrorKind,
  errorText: voiceErrorText,
  autoStopped: voiceAutoStopped,
  interrupted: voiceInterrupted,
} = voice

// ── 实时语音：上行 WS 边说边识别 + partial 回显 ──

/** 前端 params.asr.stream 镜像（出厂 true——不读后端配置；后端 stream=false 时上行仍可用，
 *  服务端改走整段转写）。实际取流式还需 AudioWorklet 可用；否则（或流式起步失败）回落
 *  既有整段 /audio 路径（useVoiceInput，行为逐字不变）。 */
const ASR_STREAM_ENABLED = true
/** 流式语音轮待上屏：final 不发帧（服务端落事件后走 chunk 流），该会话回复首个 chunk
 *  到达时以最后一条 partial（缺席 = "(语音)" 占位）补一条本地 user 条目——与整段路径
 *  200 回包本地追加同构；服务端 final 原文以 /history 为准。done 帧 / 用户发文字即复位 */
let voiceStreamPending = false
/** 实时语音启动/收音失败的具体原因（就近显示在行内错误条，不盲目回落重录） */
const liveVoiceError = ref('')
/** TTS 播报失败的非致命原因提示（点击可关闭；文字回复不受影响） */
const ttsVoiceNotice = ref('')
let lastLiveFailureCode = ''

const voiceSession = useVoiceSession({
  vad: 'client', // ：说完停顿自动提交 + 播放期开口打断（停止按钮保留兜底）
  discardOnAsrFailure: true,
  onFinal: () => {
    voiceStreamPending = true
    liveVoiceError.value = ''
  },
  onError: (info) => {
    lastLiveFailureCode = info.code
    voiceStreamPending = false
    clearAsrPartial()
    liveVoiceError.value = info.message
  },
})
const voiceSessionState = voiceSession.state

function handleSpeechNotice(event: { kind: 'asr' | 'tts'; code: string; message: string }): void {
  if (event.kind === 'tts') ttsVoiceNotice.value = event.message
}

function handleAsrPartial(event: { text: string }): void {
  setAsrPartial(event.text)
}

/** 下行 chunk：流式语音轮先补 user 条目、清回显，再走既有 delta 处理 */
function handleStreamDelta(delta: string): void {
  if (isAnchorView()) {
    // 锚点旧页：不把实时流拼到旧页尾部，只提示有新消息
    voiceStreamPending = false
    clearAsrPartial()
    if (!skippedDeltaNoted) {
      skippedDeltaNoted = true
      noteNewContent(1, false)
    }
    return
  }
  // 未在运行态（本端上一轮已 completed/failed/cancelled 后他端发起的新回合）：
  // 立即拉快照补用户消息并进入运行态（停止按钮可见、turn_ref 可从用户消息取）。
  if (!runActive.value) {
    void requestHistoryRefreshNow()
    beginRun('')
  }
  if (voiceStreamPending) {
    voiceStreamPending = false
    restoreFollow()
    transcript.value.push({
      id: nextEntryId(),
      role: 'user',
      content: asrPartial.value || '(语音)',
      timestamp: nowISO(),
      channel: 'web',
      voiceOptimistic: true,
    })
  }
  clearAsrPartial()
  handleDelta(delta)
}

/** 麦克风钮统一入口：整段路径进行中 → 交给它；流式录音中 → 停止；空闲 → 流式优先，
 *  步失败（无 Worklet / 上行未 open / 采集失败）回落整段路径 */
async function onMicClick(): Promise<void> {
  liveVoiceError.value = ''
  voice.inlineError.value = ''
  lastLiveFailureCode = ''
  if (voiceSessionState.value === 'recording') {
    await voiceSession.stop()
    return
  }
  if (voiceSessionState.value === 'connecting' || voiceSessionState.value === 'transcribing') return
  if (voiceState.value === 'idle' && !voiceDegraded.value && ASR_STREAM_ENABLED && audioWorkletSupported()) {
    clearAsrPartial()
    if (await voiceSession.start()) return
    // 只有「服务器可访问但实时 WS 通道不通」才值得退回整段录音；
    // 未绑定 asr / 密钥缺失 / 通道被占用 / 令牌错 / 麦克风异常 / 服务器不可达都已由 onError 给出准确原因，不再重录一遍。
    if (lastLiveFailureCode !== 'voice_ws_unreachable') return
  }
  voice.onMicClick()
}

// ── 图片上传：图片钮 + 剪贴板粘贴 → POST /images ──

/** 单时间线：直接 POST /images（multipart 仅 file）；200 响应体 server truth
 *  本地追加为 user 图片消息（assets=[asset_id] + assetKind=image——
 *  气泡图走 GET /assets/{ast_id}， 读面 image content-type 复用） */
const imageUpload = useImageUpload({
  onAccepted: async (content, assetId, eventId) => {
    // 锚点旧页先回到最新，避免新上传落进旧页断档；已由最新页带出的同一 event_id 不重复插条
    await ensureLatestWindow()
    restoreFollow()
    if (eventId && transcript.value.some((entry) => entry.eventId === eventId)) {
      void refreshGlobalTotal()
      await scrollToBottom()
      return
    }
    transcript.value.push({
      id: nextEntryId(),
      role: 'user',
      content,
      timestamp: nowISO(),
      channel: 'web',
      assets: [assetId],
      assetKind: 'image',
      eventId: eventId || undefined,
    })
    await scrollToBottom()
    // 上传落账后拉快照：带 event_id 去重并收口后续回复
    void requestHistoryRefreshNow()
  },
})
const { state: imageState, errorKind: imageErrorKind, errorText: imageErrorText } = imageUpload
const imageInputEl = ref<HTMLInputElement | null>(null)

function onImageButtonClick(): void {
  imageInputEl.value?.click()
}

/** 录音中 Esc = 丢弃录音（零上传 + 浮层退位 + 焦点回输入框）；
 *  非录音态零接管（composable 状态守卫，不抢浏览器/系统级 Esc 语义——onEscapeKey
 *  斜杠弹出同款纪律）。document 级监听（气泡末端可达，输入框聚焦与否均生效） */
function onGlobalKeydown(e: KeyboardEvent): void {
  if (e.key === 'Escape') voice.cancel()
}

// ── 历史：开场回看 + 向上翻页拼前序 ──

function toEntry(m: HistoryMessage): ChatEntry {
  const entry: ChatEntry = {
    id: nextEntryId(),
    role: m.role === 'assistant' ? 'assistant' : m.role === 'system' ? 'system' : 'user',
    content: m.content ?? '',
    timestamp: m.ts ?? '',
    channel: m.channel,
    assets: m.assets && m.assets.length ? m.assets : undefined,
  }
  // 图片消息种类透传（缺省不注入 → 语音占位条）
  if (m.asset_kind && entry.assets) entry.assetKind = m.asset_kind
  // 语音资产映射关联键（wire event_id 既有字段；后端只读映射）
  if (m.event_id) entry.eventId = m.event_id
  // 幂等键透传（跨端同步合并键——本地乐观条升级时使用）
  if (m.client_message_id) entry.clientMessageId = m.client_message_id
  // 未完成回复标记透传（仅为 true 才注入，与后端/归一层的条件透传口径一致）
  if (m.incomplete) entry.incomplete = true
  return entry
}

// ── 历史语音回放（GET /history/voice 只读映射；刷新后按 event_id 合并）──

const historyVoiceAssets = ref<Record<string, VoiceAssetRef[]>>({})
let historyVoiceRequest: Promise<void> | null = null
let historyVoiceLoaded = false

function applyHistoryVoiceAssets(): void {
  if (!historyVoiceLoaded) return
  const map = historyVoiceAssets.value
  if (!map || !Object.keys(map).length) return
  for (const entry of transcript.value) {
    if (entry.role !== 'assistant' || !entry.eventId || entry.audioAssets?.length) continue
    const assets = map[entry.eventId]
    if (!assets?.length) continue
    entry.audioAssets = assets.map((asset) => ({ ...asset }))
    entry.audioAutoplay = false
  }
}

async function loadHistoryVoiceAssets(): Promise<void> {
  if (historyVoiceLoaded) {
    applyHistoryVoiceAssets()
    return
  }
  if (historyVoiceRequest) {
    await historyVoiceRequest
    if (historyVoiceLoaded) applyHistoryVoiceAssets()
    return
  }
  historyVoiceRequest = (async () => {
    try {
      const data = await apiRequest<unknown>('GET', 'history/voice')
      historyVoiceAssets.value = normalizeVoiceAssetMap(data)
      historyVoiceLoaded = true
    } catch (e) {
      console.debug('[chat] 历史语音回放不可用', e)
    } finally {
      historyVoiceRequest = null
    }
  })()
  await historyVoiceRequest
  if (historyVoiceLoaded) applyHistoryVoiceAssets()
}

// ── 跨端同步：断线/回前台/他端回合的服务端历史增量合并 ──

/** 并行去抖：同一时刻只允许一个历史快照请求在飞 */
let historyRefreshInFlight = false
let lastHistoryRefreshAt = 0
/** 已发出的历史快照请求计数（请求发出时递增）。待对账的占位气泡记下标记时刻的
 *  值：只有序号更大的快照——即停止之后才发出的——才能确认「这一轮没有落账回复」。 */
let historyFetchSeq = 0
/** 在飞请求结束时唤醒的等待者（见 requestHistoryRefreshNow） */
let historyRefreshWaiters: Array<() => void> = []

/** 响应是否是认得出的历史快照（裸数组或 {messages:[...]} 信封）。形状不对的 200
 *  不是权威结果，不能据此认定「这一轮没有落账回复」。 */
function isHistorySnapshot(data: unknown): boolean {
  if (Array.isArray(data)) return true
  return typeof data === 'object' && data !== null
    && Array.isArray((data as { messages?: unknown }).messages)
}

/** 当前窗口已落账条目的最旧排序键 (ts, event_id)（无 event_id = 本地条目，不参与）。
 *  快照刷新只合并「不早于窗口最旧已落账条目」的消息：比窗口更旧的历史属于向上
 *  翻页（next_before 游标），不追加到窗底；窗口内已存在的消息保留下来供位置配对。 */
function oldestKnownKey(): [string, string] | null {
  let best: [string, string] | null = null
  for (const entry of transcript.value) {
    if (!entry.eventId || !entry.timestamp) continue
    const key: [string, string] = [entry.timestamp, entry.eventId]
    if (!best || key[0] < best[0] || (key[0] === best[0] && key[1] < best[1])) best = key
  }
  return best
}

/** GET /history 最新页快照 → 按 event_id/client_message_id 增量合并（只增不删）。
 *  单时间线：断线窗口/他端发起的回合以服务端快照补齐；只合并不早于当前窗口
 *  最旧已落账条目的消息，避免把窗口之外更早的历史追加到窗底（向上翻页只由
 *  next_before 游标承担）。锚点旧页态跳过快照合并，只提示有新消息。待对账的
 *  占位气泡（停止/中断的回复）同样由此认领。 */
async function refreshSessionHistory(): Promise<void> {
  if (historyRefreshInFlight) return
  historyRefreshInFlight = true
  lastHistoryRefreshAt = Date.now()
  historyFetchSeq += 1
  const fetchSeq = historyFetchSeq
  try {
    const data = await apiRequest<GlobalHistoryPage>(
      'GET',
      historyPath(SESSION_SNAPSHOT_LIMIT),
    )
    if (!isHistorySnapshot(data)) return // 形状不对：不合并，也不收口待对账的气泡
    // API 降序 → 合并面统一升序（与页面上滚加载顺序一致）
    const messages = normalizeMessageList(data).slice().reverse()
    if (isAnchorView()) {
      // 锚点旧页：最新快照不拼到旧页尾部（旧页+断档+最新），只提示有新消息
      const shownIds = new Set(
        transcript.value
          .map((entry) => entry.eventId)
          .filter((id): id is string => typeof id === 'string' && id.length > 0),
      )
      const unseen = messages.filter(
        (message) => message.event_id && !shownIds.has(message.event_id),
      ).length
      if (unseen > 0) noteNewContent(unseen, false)
      return
    }
    const floor = oldestKnownKey()
    // 保留窗口范围内的已知消息：mergeServerHistory 内部按 event_id 去重，但位置配对
    // （占位气泡认领本轮回复）需要快照里的用户消息在场。
    const fresh = messages.filter((message) => {
      const eventId = message.event_id ?? ''
      if (!eventId) return false
      if (!floor) return true
      if (!message.ts) return false
      return message.ts > floor[0] || (message.ts === floor[0] && eventId >= floor[1])
    })
    // 序号随合并交给纯函数：待对账气泡标记之后才发出的成功快照里仍没有人认领的，
    // 说明这一轮没有落账回复，就此收口；失败/被跳过/更早发出的快照都不会走到这里。
    const merged = mergeServerHistory(transcript.value, fresh, toEntry, {
      snapshotSeq: fetchSeq,
    })
    if (!merged.changed) return
    transcript.value = merged.entries
    applyHistoryVoiceAssets()
    if (!historyVoiceLoaded) void loadHistoryVoiceAssets()
    if (merged.settledStreaming) {
      // 断线期间该轮已收尾（run_state/done 帧随断线丢失）：按完成态收口；
      // 若该轮真实终态已经是 cancelled/failed（run_state 先一步到达，
      // 只是快照晚到替换了气泡），不要用 completed 覆盖已经正确的终态。
      awaitingReply.value = false
      sending.value = false
      hasAssistantReplied.value = true
      if (runPhase.value === 'running' || runPhase.value === 'stopping') finishRun('completed')
    }
    if (following.value) void scrollToBottom()
  } catch {
    /* 快照失败保持现状：下一次重连/回前台/发送落定会再补（待对账的占位气泡
       也保持待对账，由下一次成功的快照解除） */
  } finally {
    historyRefreshInFlight = false
    const waiters = historyRefreshWaiters
    historyRefreshWaiters = []
    for (const wake of waiters) wake()
  }
}

const HISTORY_REFRESH_MIN_INTERVAL_MS = 1500

/** 停止/中断收尾专用：不节流。已有请求在飞时，它的快照可能早于本轮落账，不能当作
 *  这一轮的权威结果：等它结束，再发属于自己的一次（仍复用同一把单飞锁，不会与其他
 *  触发面并发重复请求）。 */
async function requestHistoryRefreshNow(): Promise<void> {
  while (historyRefreshInFlight) {
    await new Promise<void>((resolve) => historyRefreshWaiters.push(resolve))
  }
  await refreshSessionHistory()
}

/** 统一触发面（重连恢复/窗口回前台/他端回合首帧/发送落定）：节流 + 单飞 */
function requestHistoryRefresh(): void {
  if (historyRefreshInFlight) return
  if (Date.now() - lastHistoryRefreshAt < HISTORY_REFRESH_MIN_INTERVAL_MS) return
  void refreshSessionHistory()
}

/** 窗口回前台：长期挂着的窗口也按服务端快照补齐他端/断线窗口消息 */
function onWindowVisibilityChange(): void {
  if (document.visibilityState === 'visible') requestHistoryRefresh()
}

// ── 全局时间线：唯一对话窗口 ──

/** 触顶阈值（沿既有 history-edge 触发面：scrollTop 低于此值即取更早一页） */
const SCROLL_TOP_THRESHOLD = 60

async function loadGlobalFirstPage(): Promise<void> {
  historyError.value = ''
  try {
    const data = await apiRequest<GlobalHistoryPage>(
      'GET',
      historyPath(HISTORY_PAGE_SIZE),
    )
    const messages = normalizeMessageList(data)
    // API 降序→ 窗内升序呈现（交互链：顶部最旧、最新在底）
    transcript.value = messages.slice().reverse().map(toEntry)
    noMore.value = data.has_more !== true
    globalCursor.value = pageCursor(data)
    setTimelineTotal(data.total)
    jumpedAway.value = false
    hasNewer.value = false
    unseenNewer.value = false
    skippedDeltaNoted = false
    newMsgCount.value = 0
    void scrollToBottom()
    void loadHistoryVoiceAssets()
  } catch (e) {
    historyError.value = e instanceof Error ? e.message : String(e)
  }
}

/** 侧栏总消息数：只取计数（limit=0 的同一端点，零消息载荷），失败静默。 */
async function refreshGlobalTotal(): Promise<void> {
  try {
    const data = await apiRequest<GlobalHistoryPage>('GET', 'history?limit=0')
    setTimelineTotal(data.total)
  } catch {
    /* 计数是点缀：失败保持上一次的值，不打扰用户 */
  }
}

// ── 消息查找 → 跳转锚点（GET /history?anchor=）──

/** 清掉短暂高亮定时器 */
function clearHighlight(): void {
  if (highlightTimer !== null) {
    clearTimeout(highlightTimer)
    highlightTimer = null
  }
}

/** 把目标消息滚到视口中间并短暂高亮（找不到元素 = 数据未渲染，静默）。 */
async function revealAnchor(eventId: string): Promise<void> {
  await nextTick()
  const el = transcriptEl.value
  if (!el) return
  // 不依赖 CSS.escape（jsdom 面未必有）：按属性遍历比对
  const target = [...el.querySelectorAll<HTMLElement>('[data-event-id]')]
    .find((node) => node.dataset.eventId === eventId)
  if (!target) return
  // jsdom 无布局面（scrollIntoView 可能缺席）：真实浏览器才有滚动，测试只验高亮
  if (typeof target.scrollIntoView === 'function') target.scrollIntoView({ block: 'center' })
  highlightEventId.value = eventId
  clearHighlight()
  highlightTimer = setTimeout(() => {
    highlightEventId.value = ''
    highlightTimer = null
  }, HIGHLIGHT_MS)
}

/**
 * 搜索跳转：以锚点为页最新端拉一页（GET /history?anchor=），整窗替换为该页，
 * 滚动定位到目标消息并短暂高亮。失败退回最新页——不让窗口变空。
 * 这条路径只读：不改会话、不写事件；「回到最新」清掉锚点参数重新拉首页回底。
 */
async function jumpToAnchor(anchor: string): Promise<void> {
  historyError.value = ''
  clearHighlight()
  highlightEventId.value = ''
  transcript.value = []
  globalCursor.value = emptyCursor()
  noMore.value = false
  // 跳到旧消息后不在底部：浮钮显形（文案切换为「回到最新」）
  following.value = false
  newMsgCount.value = 0
  unseenNewer.value = false
  skippedDeltaNoted = false
  jumpedAway.value = true
  try {
    const data = await apiRequest<GlobalHistoryPage>(
      'GET',
      `history?limit=${HISTORY_PAGE_SIZE}&anchor=${encodeURIComponent(anchor)}`,
    )
    if (routeAnchor.value !== anchor) return // 迟到的锚点页：已切走，丢弃
    const messages = normalizeMessageList(data)
    transcript.value = messages.slice().reverse().map(toEntry)
    noMore.value = data.has_more !== true
    globalCursor.value = pageCursor(data)
    setTimelineTotal(data.total)
    hasNewer.value = data.has_newer !== false
    void loadHistoryVoiceAssets()
    await revealAnchor(anchor)
  } catch (e) {
    // 先退回最新页（loadGlobalFirstPage 会清 historyError），再把原因写回
    await loadGlobalFirstPage()
    historyError.value = `无法定位这条消息：${e instanceof Error ? e.message : String(e)}`
  }
}

/** 浮钮：跳转态 = 回到最新一页并回底（清掉锚点参数 → 路由 watcher 重拉首页）；
 *  普通态 = 滚底 + 恢复跟随。 */
function onScrollBottomClick(): void {
  if (canReturnLatest.value) {
    jumpedAway.value = false
    hasNewer.value = false
    unseenNewer.value = false
    skippedDeltaNoted = false
    clearHighlight()
    highlightEventId.value = ''
    restoreFollow()
    // 首页由这里重拉；清锚点的路由变化不再触发第二次拉取
    suppressAnchorReset = true
    if (routeAnchor.value) void router.replace({ path: '/' })
    void loadGlobalFirstPage()
    return
  }
  restoreFollow()
  const el = transcriptEl.value
  if (el) el.scrollTop = el.scrollHeight
}

/** 发送/上传前的窗口前置：只有锚点旧页（搜索跳转）先回最新，避免新消息落进旧页中段
 *  （刷新后留缺口）。普通上滑加载更早页后窗口底部仍有最新页，hasNewer 只作提示，
 *  不触发重拉（否则会丢掉已加载的更早分页）。 */
async function ensureLatestWindow(): Promise<void> {
  if (!jumpedAway.value) return
  jumpedAway.value = false
  hasNewer.value = false
  unseenNewer.value = false
  skippedDeltaNoted = false
  clearHighlight()
  highlightEventId.value = ''
  restoreFollow()
  // await 首页：先替换 transcript 再插乐观条，避免迟到的首页把它们冲掉
  await loadGlobalFirstPage()
  if (routeAnchor.value) {
    suppressAnchorReset = true
    void router.replace({ path: '/' })
  }
}

function canLoadOlderGlobal(): boolean {
  const el = transcriptEl.value
  return (
    !noMore.value &&
    !!globalCursor.value.next &&
    !!el &&
    el.scrollTop < SCROLL_TOP_THRESHOLD
  )
}

async function loadOlderGlobal(): Promise<void> {
  if (loadingMore.value || !canLoadOlderGlobal()) return
  // 循环形态（顶钉住续拉）：prepend 锚定后视口仍处顶阈（真实浏览器短页钳顶 /
  // 几何缺席场景）→ 继续取更旧一页，直至离开顶阈或 has_more=false 停拉
  // 防失控 guard：后端分页异常致 has_more 恒真时止损置顶端态
  let pageGuard = 0
  while (canLoadOlderGlobal() && pageGuard < 50) {
    pageGuard += 1
    loadingMore.value = true
    const el = transcriptEl.value
    const prevHeight = el?.scrollHeight ?? 0
    const prevTop = el?.scrollTop ?? 0
    try {
      const data = await apiRequest<GlobalHistoryPage>(
        'GET',
        historyPath(HISTORY_PAGE_SIZE, globalCursor.value),
      )
      const older = normalizeMessageList(data)
      if (!older.length) {
        noMore.value = true
        break
      }
      // API 降序→ 反转后 prepend 到窗顶（窗内升序——同 loadGlobalFirstPage）
      transcript.value = [...older.slice().reverse().map(toEntry), ...transcript.value]
      globalCursor.value = pageCursor(data)
      noMore.value = data.has_more !== true
      // 插入了更旧的条目：窗口之上一定有更新（新服务端给 has_newer，旧服务端按语义推定）
      hasNewer.value = data.has_newer !== false
      applyHistoryVoiceAssets()
      if (!historyVoiceLoaded) void loadHistoryVoiceAssets()
      // 滚动锚定：视口保持在 prepend 前的位置，不跳
      await nextTick()
      if (el) el.scrollTop = prevTop + (el.scrollHeight - prevHeight)
    } catch {
      /* 加载失败保持现状，下次滚动可重试 */
      break
    } finally {
      loadingMore.value = false
    }
  }
  if (pageGuard >= 50) noMore.value = true
}

function onTranscriptScroll(): void {
  const el = transcriptEl.value
  if (!el) return
  // 跟随态机：测量先行——距底 >80px 暂停跟随、回底 ≤80px 恢复。
  // 历史翻页不改 following、不触发浮钮（jsdom 测量面恒「在底」→ 翻页滚动恒保持跟随，
  // 防「任意 scroll 事件即置 following=false」的朴素形态）。
  if (distanceFromBottom(el) > FOLLOW_BOTTOM_THRESHOLD) {
    following.value = false
  } else if (!following.value) {
    restoreFollow()
  }
  if (el.scrollTop >= SCROLL_TOP_THRESHOLD) return
  void loadOlderGlobal()
}

/** 「回到底部 / 回到最新」浮钮：文案与行为见上方 onScrollBottomClick。
 *  直写 scrollTop（jsdom 同步落底 = 测试桩写入面；真实浏览器经暂停期容器上的
 *  scroll-behavior 平滑类承担平滑动画，见模板 .chat-follow-smooth 绑定） */

// ── 发送与确认卡 ──

/** 客户端幂等键（POST /chat 去重；跨端同步合并配对键）。
 *  UUID 不可用时回落时间戳+随机串（后端白名单 [A-Za-z0-9_-]{1,128}）。 */
function newClientMessageId(): string {
  const cryptoObj = typeof crypto !== 'undefined' ? crypto : undefined
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') return cryptoObj.randomUUID()
  return `c_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`
}

async function sendText(text: string, retryOf?: ChatEntry): Promise<void> {
  // 缺对话模型：服务端必然拒收，输入与消息都不动（提示条已说明原因与入口）
  if (chatModelMissing.value) return
  voiceStreamPending = false //：文字轮的回复不得补「(语音)」条目
  // 自己发言必跟随：暂停态发送 → 强制 following=true 并滚底
  restoreFollow()
  awaitingReply.value = true
  notifyCompanionSent() // 发送 → thinking（error 定时器作废）
  // 先回最新再发（旧消息页里直接发会在时间线中段留永久缺口）
  await ensureLatestWindow()
  // 重试沿用原幂等键：万一上一次其实已落账（响应丢失），服务端去重不会产生第二条
  const clientMessageId = retryOf?.clientMessageId || newClientMessageId()
  const optimistic: ChatEntry = retryOf ?? {
    id: nextEntryId(),
    role: 'user',
    content: text,
    timestamp: nowISO(),
    channel: 'web',
    clientMessageId,
  }
  if (retryOf) {
    // 原消息上重试：清失败态，时间按本次重试刷新（不新插一条）
    retryOf.sendFailed = ''
    retryOf.timestamp = nowISO()
  } else {
    transcript.value.push(optimistic)
  }
  void scrollToBottom()
  sending.value = true
  try {
    connectStream() // 保证下行已连（挂载已连；幂等）
    const payload = {
      text,
      client_message_id: clientMessageId,
      ...(libraryId.value ? { library_id: libraryId.value } : {}),
    }
    const data = await apiRequest<{ turn_ref?: string }>('POST', 'chat', payload)
    // 发送落定：拉取快照把乐观条升级为已提交条目（补 event_id；跨端一致）
    requestHistoryRefresh()
    void refreshGlobalTotal()
    // 运行态从 POST accepted 起算；停止按钮只在此后出现。
    // 本轮未结束时再发的消息在服务端排队：不顶掉当前在跑轮的 turn_ref（停止与终态仍对应本轮），
    // 本轮结束后下一轮开始输出时再进入运行态（handleStreamDelta）
    if (!runActive.value) beginRun(data?.turn_ref || '')
  } catch (e) {
    // POST 失败：助手不会应答，等待窗与思考中态随之关闭（错误横幅 + 原消息重试承托反馈）
    awaitingReply.value = false
    resetRun()
    if (isModelNotConfiguredError(e)) {
      // 服务端明确「模型未配置/已停用」：不是网络错误，不自动重试、不重复插用户消息；
      // 重拉状态让顶部同一条提示条显形，原消息就地标未发出（带具体原因）。
      void refreshSetupStatus(true)
      const reason = modelNotConfiguredReason(e)
      optimistic.sendFailed = reason
        ? `对话模型不可用：${reason}。这条消息没有发出。`
        : MODEL_NOT_CONFIGURED_TEXT
      notifyCompanionFailed()
      return
    }
    const message = e instanceof Error ? e.message : String(e)
    error.value = message
    optimistic.sendFailed = message
    notifyCompanionFailed() // 失败支：error + 3s 回落 idle
  } finally {
    sending.value = false
    scheduleSendRefocus()
  }
}

/** 原消息上重试发送失败的一轮（同一条消息、同一幂等键，不新插气泡）。 */
function retrySend(entry: ChatEntry): void {
  if (sending.value || chatModelMissing.value || !entry.sendFailed) return
  error.value = ''
  void sendText(entry.content, entry)
}

/** 发送落定（POST /chat 无论成败）焦点回输入框——延后约两帧，
 *  落在发送引发的渲染/滚动收尾之后，不与在途更新争抢焦点 */
function scheduleSendRefocus(): void {
  if (sendRefocusTimer !== null) clearTimeout(sendRefocusTimer)
  sendRefocusTimer = setTimeout(() => {
    sendRefocusTimer = null
    inputEl.value?.focus()
  }, SEND_REFocus_DELAY_MS)
}

/** 确认卡：点击确认/拒绝 → POST /chat 的 interactive_action（action_id = 卡片 id，
 *  value 携提案 id 与 accepted）。终态只认服务端：
 *  - 响应体带 `confirm`（WS 恰好断线时的兜底）→ 直接写终态；
 *  - 没带 `confirm` → 保持待确认并标「已提交，等待回执」，可再次提交（服务端幂等）；
 *  - POST 失败 → 只提示，不把卡片标成已响应。 */
async function respondCard(entry: ChatEntry, action: string): Promise<void> {
  const interactive = entry.interactive
  if (!interactive || interactive.status || interactive.busy) return
  interactive.busy = true
  error.value = ''
  const accepted = !/取消|拒绝|否|no|cancel|reject/i.test(action)
  try {
    const proposalId = interactive.proposalId || interactive.confirm_id
    // 有提案 id 时按确认流结构化载荷发送；否则回落为普通交互按钮值。
    const value = proposalId
      ? { proposal_id: proposalId, accepted }
      : action
    const response = await apiRequest<{ confirm?: unknown }>('POST', 'chat', {
      interactive_action: {
        action_id: interactive.confirm_id,
        payload: { value },
      },
    })
    const outcome = parseConfirmOutcome(response?.confirm)
    if (outcome) {
      applyConfirmOutcome(interactive, outcome)
    } else {
      // 旧服务端/响应缺 confirm：不臆造成功，等 WS confirm_result；
      // 断线时用户可重复点击（服务端按 proposal_id 幂等返回原终态）。
      interactive.submitted = true
      interactive.busy = false
    }
  } catch (e) {
    interactive.busy = false
    error.value = `操作没有送达：${e instanceof Error ? e.message : String(e)}`
    return
  }
}

async function handleSend(e?: Event): Promise<void> {
  if (e && (e as KeyboardEvent).shiftKey) return
  const text = inputText.value.trim()
  // 缺对话模型：发送被禁用（草稿原样保留，配置好后可直接发送）
  if (!text || sending.value || chatModelMissing.value) return
  inputText.value = ''
  showSlashPopover.value = false
  await sendText(text)
}

/** Enter 发送：斜杠前缀走命令通道，其余走对话流；输入法组合期不触发 */
function onEnterKey(): void {
  if (composing.value) return
  const text = inputText.value.trim()
  if (!text) return
  if (text.startsWith('/')) void handleSlashCommand(text)
  else void handleSend()
}

// ── 斜杠命令 ──

function onChatInput(): void {
  showSlashPopover.value = inputText.value.startsWith('/')
}

/**  ：Esc 关斜杠命令弹出层 + 焦点回输入框（命令过滤输入不中断）。
 *  仅弹出层在场时接管——不抢浏览器/系统级 Esc 语义；IME 组合期让位（Esc 归输入法取消） */
function onEscapeKey(): void {
  if (composing.value || !showSlashPopover.value) return
  showSlashPopover.value = false
  inputEl.value?.focus()
}

function fillSuggestion(text: string): void {
  inputText.value = text
  // 同步回填 DOM（Vue 渲染为微任务异步——点击建议应立即可见于输入框）
  if (inputEl.value) {
    inputEl.value.value = text
    // 聚焦 + 光标置末（回填不直发，误触零代价——零 POST）
    inputEl.value.focus()
    const end = inputEl.value.value.length
    inputEl.value.setSelectionRange(end, end)
  }
}

/** 头像图解析（stores/brand 外置面）：user→用户头像，assistant→AI 头像，
 *  system 保持"系统"文字珠不配图；无图返回空串 → 模板回退 CSS 珠。 */
function avatarFor(role: string): string {
  if (role === 'user') return avatars.value.user ?? ''
  if (role === 'assistant') return avatars.value.ai ?? ''
  return ''
}

function selectSlashCmd(cmd: string): void {
  inputText.value = `${cmd} `
  showSlashPopover.value = false
}

async function handleSlashCommand(text: string): Promise<void> {
  inputText.value = ''
  showSlashPopover.value = false
  const cmd = text.split(/\s+/)[0]
  const arg = text.slice(cmd.length).trim()
  const echo = (content: string): void => {
    transcript.value.push({ id: nextEntryId(), role: 'assistant', content, timestamp: nowISO(), channel: 'web' })
  }
  if (cmd === '/soul') {
    void router.push('/soul')
  } else if (cmd === '/model') {
    echo(arg ? '请用顶栏的模型选择器切换（与「设置 · 模型」同一处生效）。' : '请用顶栏的模型选择器切换对话模型。')
  } else if (cmd === '/continue') {
    echo('当前对话就在这条时间线里——向上滚动即可回看更早的内容。')
  } else if (cmd === '/ingest-status') {
    await sendCommand(cmd)
    return
  } else if (cmd === '/remember') {
    echo('这个功能暂未开放，敬请期待。')
  } else {
    echo(`未知命令：${cmd}`)
  }
  await scrollToBottom()
}

/** 指令经既有 POST /chat 提交（不新建端点）；结果由 command 帧回显。 */
async function sendCommand(text: string): Promise<void> {
  restoreFollow()
  awaitingReply.value = true
  transcript.value.push({
    id: nextEntryId(),
    role: 'user',
    content: text,
    timestamp: nowISO(),
    channel: 'web',
  })
  void scrollToBottom()
  sending.value = true
  try {
    connectStream()
    await apiRequest('POST', 'chat', { text })
  } catch (e) {
    awaitingReply.value = false // 没发出去就不会有应答：思考中态随之关闭
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    sending.value = false
    scheduleSendRefocus()
  }
}

// ── 复制（剪贴板优先，execCommand 兜底）+ 对勾反馈 ──

/** 复制成功 → 按钮变对勾「已复制」1.2s 还原（成功支与 execCommand 兜底支同反馈，
 *  定时器在剪贴板写入落定之后调度——fake timers 先换钟后可推进） */
function markCopied(id: number): void {
  copiedId.value = id
  if (copyFeedbackTimer !== null) clearTimeout(copyFeedbackTimer)
  copyFeedbackTimer = setTimeout(() => {
    copiedId.value = null
    copyFeedbackTimer = null
  }, 1200)
}

async function copyContent(entry: ChatEntry): Promise<void> {
  try {
    await navigator.clipboard.writeText(entry.content)
  } catch {
    const ta = document.createElement('textarea')
    ta.value = entry.content
    document.body.appendChild(ta)
    ta.select()
    document.execCommand('copy')
    document.body.removeChild(ta)
  }
  markCopied(entry.id)
}

// ── 生命周期 ──

/** 单窗复位：清转写、连接与分页游标；重新连接全局流并加载最新页。 */
function resetView(): void {
  connection?.dispose()
  connection = null
  transcript.value = []
  error.value = ''
  historyError.value = ''
  streamStatus.value = 'closed'
  hasAssistantReplied.value = false
  loadingMore.value = false
  noMore.value = false
  globalCursor.value = emptyCursor()
  playedAssets.clear()
  // 复位语音映射快照：本页新落账的 delivery 可能不在旧快照内，重新拉一次。
  historyVoiceAssets.value = {}
  historyVoiceLoaded = false
  // 复位跟随/等待态（following 复位 true、浮钮消隐、计数归零）
  restoreFollow()
  awaitingReply.value = false
  unseenNewer.value = false
  skippedDeltaNoted = false
  resetRun()
}

/** 全局时间线窗：复位后挂载即加载首页并连接唯一 `/stream` 下行。 */
function resetForGlobal(): void {
  resetView()
  connectStream()
  void loadGlobalFirstPage()
}

// ── overlay 回合通知：与主窗同属一条广播流，通知只做轻量对账 ──

/** 合并窗口（ms）：一次语音回合会连发 user / assistant 两条通知 */
const OVERLAY_REFRESH_DELAY_MS = 250
let overlayRefreshTimer: ReturnType<typeof setTimeout> | null = null
let unsubscribeOverlayConversation: (() => void) | null = null
let overlaySubscriptionActive = true
/** 「模型未配置」状态订阅的取消函数（挂载订阅、卸载清表）。 */
let stopSetupStatusWatch: (() => void) | null = null

/** overlay 与主窗连接同一条 `/stream` 广播流（消息帧已实时到达）；
 *  通知到达时只做节流的快照对账与总数刷新，不整窗重拉（避免覆盖已加载的更早分页）。 */
function onOverlayConversationChanged(_change: OverlayConversationChange): void {
  if (overlayRefreshTimer !== null) clearTimeout(overlayRefreshTimer)
  overlayRefreshTimer = setTimeout(() => {
    overlayRefreshTimer = null
    requestHistoryRefresh()
    void refreshGlobalTotal()
  }, OVERLAY_REFRESH_DELAY_MS)
}

watch(connectionEpoch, () => {
  libraryId.value = ''
  void loadKnowledgeLibraries()
  // 切换后端：旧后端的配置状态作废，按新连接重拉（等在途旧请求落定后再拉）
  void refreshSetupStatus(true)
})

onMounted(() => {
  void loadKnowledgeLibraries()
  // 启动即拉「模型未配置」状态（缺配置期间低频轮询，ready 后停表）
  stopSetupStatusWatch = startSetupStatusWatch()
  // 搜索跳转：`/?anchor=<event_id>` 挂载即定位（路由参数是唯一真相，可刷新）
  if (routeAnchor.value) {
    connectStream()
    void jumpToAnchor(routeAnchor.value)
  } else {
    resetForGlobal()
  }
  void subscribeOverlayConversationChanged((change) => onOverlayConversationChanged(change)).then((off) => {
    if (!off) return
    if (!overlaySubscriptionActive) {
      off()
      return
    }
    unsubscribeOverlayConversation = off
  })
  // 录音中 Esc 丢弃监听（document 级——输入框聚焦与否均可达，见 onGlobalKeydown）
  document.addEventListener('keydown', onGlobalKeydown)
  // 跨端同步：窗口回前台按服务端快照补齐他端消息（断线期/他端发起的回合）
  document.addEventListener('visibilitychange', onWindowVisibilityChange)
  // 挂载自聚焦：渲染落定后无其他焦点占用（路由查询未引发别处聚焦）
  // 时输入框自聚焦——键盘流零鼠标往返
  void nextTick().then(() => {
    const active = document.activeElement
    if (!active || active === document.body) inputEl.value?.focus()
  })
})

// 搜索跳转锚点变化（同一路由页内从搜索结果进入）：带锚点 = 定位；锚点清空 = 回最新页
watch(routeAnchor, (anchor, prev) => {
  if (anchor === prev) return
  if (anchor) {
    void jumpToAnchor(anchor)
    return
  }
  if (suppressAnchorReset) {
    suppressAnchorReset = false
    return
  }
  resetForGlobal()
})

// 切换连接档案 = 旧 WS/语音/在途状态全部作废，草稿按新作用域重载。
watch(connectionEpoch, () => {
  // 换连接档案 = 换后端：上一套库的总条数不能留在侧栏
  setTimelineTotal(null)
  connection?.dispose()
  connection = null
  clearAudioQueue()
  clearAsrPartial()
  transcript.value = []
  streamStatus.value = 'closed'
  sending.value = false
  awaitingReply.value = false
  hasAssistantReplied.value = false
  resetRun()
  inputText.value = readScopedState('chatDraft')
  if (routeAnchor.value) {
    connectStream()
    void jumpToAnchor(routeAnchor.value)
  } else {
    resetForGlobal()
  }
})

// 草稿按 `profile_id:server_id` 隔离持久化（切换档案后写入新作用域）。
watch(inputText, (value) => {
  writeScopedState('chatDraft', value)
})

onUnmounted(() => {
  connection?.dispose()
  stopSetupStatusWatch?.()
  stopSetupStatusWatch = null
  clearAudioQueue()
  connection = null
  if (copyFeedbackTimer !== null) clearTimeout(copyFeedbackTimer)
  if (sendRefocusTimer !== null) clearTimeout(sendRefocusTimer)
  clearHighlight()
  overlaySubscriptionActive = false
  unsubscribeOverlayConversation?.()
  unsubscribeOverlayConversation = null
  if (overlayRefreshTimer !== null) clearTimeout(overlayRefreshTimer)
  overlayRefreshTimer = null
  // 录音中切路由 → 录音丢弃零半成品上传 + Esc 监听拆除
  document.removeEventListener('keydown', onGlobalKeydown)
  document.removeEventListener('visibilitychange', onWindowVisibilityChange)
  voice.dispose()
  voiceSession.dispose() // ：录音中卸载 = 收尾（服务端断连亦视同 end）
  unsubscribeVoiceIdle()
  clearAsrPartial()
  imageUpload.dispose() // ：在途上传续延作废（卸载后零回填）
})
</script>

<template>
  <div class="chat-layout">
    <div class="chat-main">
      <!-- 后台任务面板：真实状态查询/取消；结果由主对话统一交付 -->
      <BackgroundTaskPanel />

      <!-- 模型未配置提示条：正常文档流顶部，不遮挡消息与输入框；缺对话模型时
           禁用发送（缺向量/重排/识图只提示，不拦聊天） -->
      <ModelSetupBanner />

      <!-- 消息区（following=false 期间容器启用 scroll-behavior：浮钮点击的滚底直写
           在真实浏览器走平滑动画，jsdom 无布局面即时落底） -->
      <div
        v-if="visibleEntries.length > 0"
        ref="transcriptEl"
        data-testid="chat-transcript"
        class="chat-messages"
        :class="{ 'chat-follow-smooth': !following }"
        @scroll="onTranscriptScroll"
      >
        <!-- 向上翻页状态条 -->
        <div v-if="loadingMore" class="history-edge">正在加载更早的消息…</div>
        <div v-else-if="noMore" class="history-edge">——已经到最早的消息了 ——</div>
        <template v-for="msg in visibleEntries" :key="msg.id">
          <!-- 安排变更通知卡片（intention_notice 帧）：独立卡片，与确认卡同一视觉族，
               不做成一条聊天气泡 -->
          <div
            v-if="msg.intentionNotice"
            class="confirm-card intention-notice-card"
            :class="msg.intentionNotice.action === 'created' ? 'cc-executed' : 'cc-rejected'"
            data-testid="intention-notice-card"
            :data-notice-action="msg.intentionNotice.action"
          >
            <div class="cc-head">
              <span class="cc-icon">{{ msg.intentionNotice.action === 'created' ? '+' : '−' }}</span>
              <span class="cc-title">{{ intentionNoticeHeading(msg.intentionNotice.action) }}</span>
              <span class="cc-badge">{{ intentionNoticeHorizon(msg.intentionNotice.horizon) }}</span>
            </div>
            <div class="cc-body">
              <div class="intention-notice-name">{{ msg.intentionNotice.title || '（未命名安排）' }}</div>
              <div
                v-if="intentionNoticeMeta(msg.intentionNotice)"
                class="intention-notice-meta"
                data-testid="intention-notice-meta"
              >{{ intentionNoticeMeta(msg.intentionNotice) }}</div>
            </div>
          </div>
          <div
            v-else
            class="msg"
            :class="[
              msg.role === 'user' ? 'msg-user' : 'msg-ai',
              { 'msg-flash': highlightEventId && msg.eventId === highlightEventId },
            ]"
            :data-event-id="msg.eventId || undefined"
            data-testid="chat-message"
          >
            <div class="msg-avatar" :class="msg.role === 'user' ? 'user' : 'ai'">
              <AuthedImage v-if="avatarFor(msg.role)" :src="avatarFor(msg.role)" alt="" />
              <span v-else-if="msg.role === 'assistant'">{{ brand.ai_name }}</span>
              <span v-else-if="msg.role === 'system'">系统</span>
              <span v-else>{{ brand.user_name }}</span>
            </div>
            <div class="msg-content">
              <div class="msg-name">
                {{ msg.role === 'user' ? brand.user_name : msg.role === 'system' ? '系统' : brand.ai_name }}
                <span class="channel-badge web">🌐Web</span>
                <span v-if="msg.incomplete" class="incomplete-badge" data-testid="incomplete-badge">未完成</span>
              </div>
              <!-- eslint-disable-next-line vue/no-v-html ——内容经 renderMarkdown 转义 -->
              <div class="msg-body" v-html="renderMarkdown(msg.content)"></div>
              <p v-if="msg.streaming && msg.content" class="stream-caret">▍</p>

              <!-- 知识引用条：来源档 + 文件名 + 定位（音频含时间坐标）；
                   双源合并条目仍是一条，摘录正文只显示一份；裸 event_id/version_hash 不渲染 -->
              <div
                v-if="msg.citations && msg.citations.length"
                class="answer-citations"
                data-testid="answer-citations"
              >
                <div
                  v-for="(citation, ci) in msg.citations"
                  :key="ci"
                  class="citation-item"
                  data-testid="citation-item"
                >
                  <span class="citation-source">{{ citation.source_type }}</span>
                  <span v-if="citation.filename" class="citation-file">{{ citation.filename }}</span>
                  <span v-if="citation.location" class="citation-location">{{ citation.location }}</span>
                  <span v-if="citation.excerpt" class="citation-excerpt">{{ citation.excerpt }}</span>
                </div>
              </div>

              <!-- 工具调用内联卡（点击头部/卡片展开收起参数） -->
              <div v-if="msg.toolCalls && msg.toolCalls.length" class="mt-2 space-y-1">
                <div
                  v-for="tc in msg.toolCalls"
                  :key="tc.id"
                  class="tool-call-card"
                  :class="{ expanded: tc.open }"
                  :aria-expanded="tc.open ? 'true' : 'false'"
                  @click="tc.open = !tc.open"
                >
                  <div class="tool-call-header">
                    <span>🔧 {{ tc.tool_name }}</span>
                    <span class="tool-expand-icon">{{ tc.open ? '▴' : '▾' }}</span>
                  </div>
                  <!-- ：生成资产缩略图（点击新窗口看原图；不随参数区收起） -->
                  <div v-if="tc.assets && tc.assets.length" class="tool-assets" data-testid="tool-assets">
                    <button
                      v-for="assetId in tc.assets"
                      :key="assetId"
                      type="button"
                      class="tool-asset-link"
                      :aria-label="`查看生成的图片（${assetId}）`"
                      @click.stop="openAssetPreview(assetSrc(assetId))"
                    >
                      <AuthedImage class="tool-asset-thumb" :src="assetSrc(assetId)" alt="生成的图片" loading="lazy" />
                    </button>
                  </div>
                  <div v-if="tc.open" class="tool-call-body">
                    <div class="tool-section-label">参数</div>
                    <pre class="tool-pre">{{ tc.args }}</pre>
                  </div>
                </div>
              </div>

              <!-- 统一确认卡（独立操作面板，与普通回复视觉隔离） -->
              <div
                v-if="msg.interactive"
                class="confirm-card"
                :class="`cc-${msg.interactive.status || 'pending'}`"
                data-testid="confirm-card"
                :data-confirm-status="msg.interactive.status || 'pending'"
              >
                <div class="cc-head">
                  <span class="cc-icon">{{ confirmIcon(msg.interactive) }}</span>
                  <span class="cc-title">{{ msg.interactive.title }}</span>
                  <span class="cc-badge"><i class="cc-dot"></i>{{ confirmBadge(msg.interactive) }}</span>
                </div>
                <div class="cc-body">{{ msg.interactive.body }}</div>
                <div v-if="msg.interactive.status" class="cc-result">{{ msg.interactive.resultText }}</div>
                <div v-else class="cc-actions">
                  <div v-if="msg.interactive.submitted" class="cc-hint" data-testid="confirm-pending-hint">
                    已提交，正在等服务器回执。若一直没有变化，可以再点一次确认（重复提交不会重复执行）。
                  </div>
                  <button
                    v-for="opt in msg.interactive.options"
                    :key="opt"
                    type="button"
                    class="cc-btn"
                    :class="opt === '确认' ? 'primary' : ''"
                    :disabled="msg.interactive.busy"
                    @click="respondCard(msg, opt)"
                  >
                    {{ opt }}
                  </button>
                  <button
                    v-if="!msg.interactive.options.includes('取消')"
                    type="button"
                    class="cc-btn ghost"
                    :disabled="msg.interactive.busy"
                    @click="respondCard(msg, '取消')"
                  >
                    取消
                  </button>
                </div>
              </div>

              <!-- 语音回放组（live audio 帧 / 历史映射共用；一句一资产，按轮次
                   聚合为一个组。自动播放仅首个未流式播放过的资产；history 恒
                   不自动播放——刷新后由用户点击回放） -->
              <div
                v-if="msg.audioAssets && msg.audioAssets.length"
                class="audio-playback mt-2"
                data-testid="audio-playback"
                role="group"
                aria-label="语音消息"
                :data-asset-id="msg.audioAssets[0].assetId"
              >
                <button
                  type="button"
                  class="voice-replay-btn"
                  :aria-label="`播放语音回复（${msg.audioAssets.length} 句）`"
                  @click="replayEntryAudio(msg)"
                >
                  <svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true" focusable="false">
                    <path d="M4 9v6h4l5 4V5L8 9H4z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" />
                    <path d="M16 8.5a5 5 0 0 1 0 7M18.5 6a8.5 8.5 0 0 1 0 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
                  </svg>
                  <span>播放语音</span>
                  <span v-if="msg.audioAssets.length > 1" class="voice-replay-count">{{ msg.audioAssets.length }} 句</span>
                </button>
                <audio
                  :ref="(el) => onAudioEl(el, msg.audioAssets![0], msg.audioAutoplay !== false)"
                  :src="assetSrc(msg.audioAssets[0].assetId)"
                  :title="msg.audioAssets[0].assetId"
                  :aria-label="`语音回复（${msg.audioAssets[0].format}）`"
                  preload="none"
                  class="voice-replay-audio"
                ></audio>
              </div>

              <!-- 语音占位条（消息携 assets → 「🎤 语音」占位条，点击经
                   GET /assets/{ast_id} 回听；文本气泡不受影响——文本始终第一交付；
                   assets 缺席 = 本分支零渲染，现状逐字不变） -->
              <!-- 图片气泡（assetKind=image → assets 逐条缩略图；
                   缺省走下方语音占位条） -->
              <div v-if="msg.assetKind === 'image'" class="tool-assets chat-image-assets">
                <div
                  v-for="astId in msg.assets || []"
                  :key="astId"
                  class="chat-image-cell"
                >
                  <button
                    type="button"
                    class="tool-asset-link"
                    data-testid="chat-image-asset"
                    :data-asset-id="astId"
                    :aria-label="`查看图片（${astId}）`"
                    @click="openAssetPreview(assetSrc(astId))"
                  >
                    <AuthedImage class="tool-asset-thumb" :src="assetSrc(astId)" alt="发送的图片" loading="lazy" />
                  </button>
                  <SaveToGalleryButton :asset-id="astId" />
                </div>
              </div>
              <template v-else>
              <button
                v-for="astId in msg.assets || []"
                :key="astId"
                type="button"
                class="voice-clip mt-2"
                data-testid="voice-clip"
                :data-asset-id="astId"
                :aria-label="`语音消息，点击回听（${astId}）`"
                @click="playVoiceAsset(astId)"
              >
                🎤 语音
              </button>
              </template>

              <!-- 消息操作行（A10b 定形，UI2 补重试）：常显固定一行，时间 HH:MM +
                   复制（+ 发送失败时的「重试」）；时间悬停给完整日期；行高固定不推动
                   布局；只放已实现的按钮 -->
              <div class="msg-actions">
                <span class="msg-time" :title="formatFullDate(msg.timestamp)" :aria-label="`发送时间 ${formatFullDate(msg.timestamp)}`">
                  {{ formatClock(msg.timestamp) }}
                </span>
                <button
                  v-if="msg.content"
                  type="button"
                  class="msg-action-btn"
                  :class="{ 'is-copied': copiedId === msg.id }"
                  @click="copyContent(msg)"
                >
                  {{ copiedId === msg.id ? '✓ 已复制' : '复制' }}
                </button>
                <button
                  v-if="msg.sendFailed"
                  type="button"
                  class="msg-action-btn is-retry"
                  data-testid="msg-retry"
                  :title="msg.sendFailed"
                  :disabled="sending || chatModelMissing"
                  @click="retrySend(msg)"
                >
                  重试
                </button>
                <span v-if="msg.sendFailed" class="msg-failed" :title="msg.sendFailed">
                  发送失败
                </span>
              </div>
            </div>
          </div>
        </template>

        <!-- 思考中（现行文案保留 + role=status/aria-live=polite 读屏
             可感知等待 + .thinking-dots 三点呼吸（纯 CSS，样式在 style.css）；
             首个 delta 到达即随 thinking 消失） -->
        <div v-if="thinking" class="msg msg-ai" role="status" aria-live="polite">
          <div class="msg-avatar ai">
            <AuthedImage v-if="avatarFor('assistant')" :src="avatarFor('assistant')" alt="" />
            <span v-else>{{ brand.ai_name }}</span>
          </div>
          <div class="msg-content">
            <div class="msg-body" style="color: var(--text-dim)">
              {{ brand.ai_name }} 正在思考…
              <span class="thinking-dots" aria-hidden="true">
                <span class="thinking-dot"></span>
                <span class="thinking-dot"></span>
                <span class="thinking-dot"></span>
              </span>
            </div>
          </div>
        </div>
      </div>

      <!-- 空状态（统一 .empty-state 三态容器——温情化收编，结构零漂移） -->
      <div v-else class="chat-empty empty-state">
        <div class="msg-avatar ai" style="width: 56px; height: 56px; font-size: 22px; margin-bottom: 16px">
          <AuthedImage v-if="avatarFor('assistant')" :src="avatarFor('assistant')" alt="" />
          <span v-else>{{ brand.ai_name }}</span>
        </div>
        <h1 style="font-size: 20px; font-weight: 600; color: var(--text-body); margin-bottom: 12px">有什么可以帮助你的？</h1>
        <div class="suggestions">
          <button v-for="s in suggestions" :key="s" type="button" class="memory-card suggestion-btn" @click="fillSuggestion(s)">
            {{ s }}
          </button>
        </div>
      </div>

      <!-- 输入区 -->
      <div class="chat-input-area">
        <!-- 浮钮（following=false 显形；canReturnLatest 时即使贴底也显形——搜索跳转的
             锚点页往往正好落在页底，following 会被 restoreFollow 置真，只靠 !following
             会让「回到最新」消失）。两种语义：跳转看旧消息后是「回到最新」（重拉首页并
             回底），普通上滚是「回到底部」（滚底 + 恢复跟随） -->
        <button
          v-if="!following || canReturnLatest"
          type="button"
          class="scroll-bottom-btn"
          :aria-label="canReturnLatest ? '回到最新' : '回到底部'"
          @click="onScrollBottomClick"
        >
          <span aria-hidden="true">↓</span>
          <span>{{ canReturnLatest ? '回到最新' : '回到底部' }}</span>
          <span v-if="newMsgCount > 0" class="scroll-bottom-count">{{ newMsgCount }}</span>
        </button>
        <ErrorBanner :message="error" />
        <ErrorBanner :message="historyError" />
        <ErrorBanner :message="stopError" />
        <!-- 知识库范围（可选；接口缺席/失败 = 整行隐藏，聊天零影响） -->
        <div v-if="knowledgeLibraries.length" class="chat-library-row">
          <span class="chat-library-label">知识库</span>
          <select
            v-model="libraryId"
            data-testid="chat-library-select"
            class="chat-library-select"
            aria-label="知识库范围"
          >
            <option value="">不限定（AI 自己找）</option>
            <option
              v-for="lib in knowledgeLibraries"
              :key="lib.library_id"
              :value="lib.library_id"
            >
              {{ lib.name }}
            </option>
          </select>
        </div>
        <!-- 选中某个库时补一句它的说明（单行截断，不撑高输入区） -->
        <div
          v-if="selectedLibraryDescription"
          class="chat-library-desc"
          data-testid="chat-library-desc"
          :title="selectedLibraryDescription"
        >
          {{ selectedLibraryDescription }}
        </div>
        <!-- 浏览器自动播放拦截（AudioContext suspended）→ 可见提示，点击恢复 -->
        <button
          v-if="audioBlocked"
          type="button"
          data-testid="audio-blocked-notice"
          class="status-notice"
          role="status"
          @click="resumeAudioPlayback"
        >
          浏览器拦截了语音自动播放，点击此处恢复
        </button>
        <p
          v-if="statusNotice"
          data-testid="error-banner"
          role="status"
          class="status-notice"
        >
          {{ statusNotice }}
        </p>
        <!-- 录音浮层（输入区上方——recording = 时长走动 + 停止/取消；
             uploading = 转写中… + 60s 满/中断提示；error = 错误条 + 重录动线。
             503 错误条含「绑定 asr 渠道」指路 + /settings 链接；
             权限被拒不进浮层（行内错误条承托）。
             DOM 恒在：首次录音起节点常驻，退位走 hidden/aria-hidden；内容面
             overlayFace 在 idle 保持上一态（隐藏节点内容与快照一致） -->
        <div
          v-if="voiceOverlayMounted"
          data-testid="chat-mic-overlay"
          class="chat-mic-overlay"
          role="status"
          aria-live="polite"
          :hidden="!voiceOverlayVisible"
          :aria-hidden="voiceOverlayVisible ? undefined : 'true'"
        >
          <template v-if="voiceOverlayFace === 'recording'">
            <span class="mic-rec-dot" aria-hidden="true"></span>
            <span class="mic-timer">{{ voiceElapsed }}</span>
            <span class="mic-overlay-label">正在录音</span>
            <button type="button" class="mic-stop-btn" @click="voice.stopAndSend()">停止</button>
            <button type="button" class="mic-cancel-btn" @click="voice.cancel()">取消</button>
          </template>
          <template v-else-if="voiceOverlayFace === 'uploading'">
            <span class="mic-uploading-label">转写中…</span>
            <span v-if="voiceAutoStopped" class="mic-hint">已达 60s 上限，自动发送转写</span>
            <span v-if="voiceInterrupted" class="mic-hint">录音中断：正在上传已采集部分</span>
          </template>
          <template v-else>
            <p class="mic-error-bar" role="alert">{{ voiceErrorText }}</p>
            <router-link
              v-if="voiceErrorKind === 'asr-absent'"
              class="mic-settings-link"
              to="/settings"
            >
              前往语音服务设置处理
            </router-link>
            <span class="mic-retry-hint">点击麦克风重新录音</span>
          </template>
        </div>
        <!--  实时语音浮层：流式录音中（边说边识别；再点麦克风或「停止」收尾） -->
        <div
          v-if="voiceSessionState !== 'idle'"
          data-testid="chat-voice-live"
          class="chat-mic-overlay"
          role="status"
          aria-live="polite"
        >
          <span class="mic-rec-dot" aria-hidden="true"></span>
          <span class="mic-overlay-label">{{ voiceSessionState === 'connecting' ? '连接中…' : voiceSessionState === 'transcribing' ? '识别中…' : '正在聆听（边说边识别）' }}</span>
          <button v-if="voiceSessionState === 'recording'" type="button" class="mic-stop-btn" @click="voiceSession.stop()">停止</button>
        </div>
        <p v-if="liveVoiceError" data-testid="live-voice-error" class="mic-permission-bar" role="alert">
          {{ liveVoiceError }}
        </p>
        <p
          v-if="ttsVoiceNotice"
          data-testid="tts-voice-notice"
          class="mic-permission-bar"
          role="status"
          title="点击关闭提示"
          @click="ttsVoiceNotice = ''"
        >
          {{ ttsVoiceNotice }}
        </p>
        <!-- 权限/启动失败行内错误条（权限被拒零浮层现身——此处就近承托；
             重试点按可再请求——不缓存「已拒绝」态） -->
        <p v-if="voiceInlineError" class="mic-permission-bar" role="alert">
          {{ voiceInlineError }}
        </p>
        <!-- 图片上传错误条（503 = vision 缺席指路 /settings 绑定（
             同款恒在场路由链接）；400/413/415/预检拒绝 = 原因 + 重选即重试；成功即退位） -->
        <div v-if="imageState === 'error'" data-testid="chat-image-error" class="chat-image-error" role="alert">
          <p class="mic-error-bar">{{ imageErrorText }}</p>
          <router-link v-if="imageErrorKind === 'vision-absent'" class="mic-settings-link" to="/settings">
            前往设置绑定 vision
          </router-link>
          <span v-else class="mic-retry-hint">重新选择图片即可重试</span>
        </div>
        <!-- 缺对话模型：发送被禁用，就地说明原因（草稿保留；配置入口在顶部提示条） -->
        <p
          v-if="chatModelMissing"
          class="chat-send-blocked"
          data-testid="chat-send-blocked"
          role="status"
        >
          {{ chatBlockedText }}
        </p>
        <div class="chat-input-box">
          <!-- 斜杠命令弹出层（过滤 + 选中回填） -->
          <div v-if="showSlashPopover && filteredSlashCommands.length" class="slash-popover">
            <div v-for="sc in filteredSlashCommands" :key="sc.cmd" class="slash-cmd">
              <button type="button" class="slash-cmd-name" @click="selectSlashCmd(sc.cmd)">{{ sc.cmd }}</button>
              <span class="slash-cmd-desc">{{ sc.desc }} <span class="text-slate-700">{{ sc.example }}</span></span>
            </div>
          </div>
          <!--  partial 回显（输入区内；不写入草稿——用户已键入的文字不被覆盖） -->
          <div v-if="asrPartial" data-testid="chat-asr-partial" class="chat-asr-partial" aria-live="polite">
            {{ asrPartial }}
          </div>
          <textarea
            v-model="inputText"
            ref="inputEl"
            data-testid="chat-input"
            class="chat-input"
            :placeholder="`和${brand.ai_name}说点什么... 或输入 / 使用斜杠命令`"
            rows="1"
            @keydown.enter.exact.prevent="onEnterKey"
            @keydown.esc="onEscapeKey"
            @compositionstart="composing = true"
            @compositionend="composing = false"
            @input="onChatInput"
            @paste="imageUpload.onPaste"
          ></textarea>
          <!-- 图片钮（composer 序 [textarea][🖼][🎙][发送]；隐藏 file input
               承载选择；上传中禁重复（disabled）；剪贴板粘贴图片走同一上传流） -->
          <input
            ref="imageInputEl"
            type="file"
            data-testid="chat-image-input"
            class="chat-image-input"
            :accept="IMAGE_ACCEPT"
            hidden
            @change="imageUpload.onFileChange"
          />
          <button
            type="button"
            data-testid="chat-image"
            class="chat-mic-btn chat-image-btn"
            aria-label="发送图片"
            title="发送图片（也可直接粘贴截图）"
            :disabled="imageState === 'uploading'"
            @click="onImageButtonClick"
          >
            🖼
          </button>
          <!-- 麦克风钮（composer 新序 [textarea][图标钮][麦克风][回放][发送]——语音与
               文字并列输入面非互斥，有文本不让位；录音中 is-recording active 态（语义
               token 色面 + aria-pressed）；mediaDevices 缺席 = aria-disabled + title
               降级面（disabled 属性不用——置灰观测面走 aria 语义， 断言面）；
               上传中禁重复（disabled）；图标为 SVG，aria/testid 契约不变） -->
          <button
            type="button"
            data-testid="chat-mic"
            class="chat-mic-btn"
            :class="{ 'is-recording': voiceState === 'recording' || voiceSessionState === 'recording' }"
            aria-label="语音输入"
            :aria-pressed="voiceState === 'recording' || voiceSessionState === 'recording' ? 'true' : 'false'"
            :aria-disabled="voiceDegraded ? 'true' : undefined"
            :title="voiceDegraded ? '当前环境不支持麦克风录音（需浏览器提供媒体设备支持）' : '点击开始录音，再次点击发送转写'"
            :disabled="voiceState === 'uploading'"
            @click="onMicClick()"
          >
            <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false">
              <rect x="9" y="3" width="6" height="11" rx="3" fill="none" stroke="currentColor" stroke-width="1.8" />
              <path d="M5 11a7 7 0 0 0 14 0M12 18v3" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
            </svg>
          </button>
          <!-- 最近一条语音回复的回放钮（扬声器图标）：无语音时禁用；点击按 seq
               顺序播放该条消息的全部资产；与麦克风输入面互不抢占 -->
          <button
            type="button"
            data-testid="chat-replay"
            class="chat-mic-btn chat-replay-btn"
            aria-label="回放最近一条语音回复"
            :title="lastVoiceEntry ? '播放最近一条语音回复' : '暂无可回放的语音'"
            :disabled="!lastVoiceEntry"
            @click="replayEntryAudio(lastVoiceEntry)"
          >
            <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false">
              <path d="M4 9v6h4l5 4V5L8 9H4z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" />
              <path d="M16 8.5a5 5 0 0 1 0 7M18.5 6a8.5 8.5 0 0 1 0 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
            </svg>
          </button>
          <!-- 语音插话（本地立即静音 → 下行 interrupt；确认前不声称已打断）。
               仅在实时语音在播时出现，文字聊天界面零变化。 -->
          <VoiceInterruptButton
            :visible="voicePlaying"
            :pending="interruptPending !== null"
            @interrupt="onInterruptSpeech"
          />
          <!-- 运行停止（accepted → 停止中；run_state(cancelled) → 已停止） -->
          <RunStopButton :phase="runPhase" @stop="onStopRun" />
          <button
            type="button"
            data-testid="chat-send"
            class="send-btn"
            :disabled="sending || chatModelMissing || !inputText.trim()"
            @click="handleSend()"
          >
            发送
          </button>
        </div>
      </div>
    </div>

    <!-- 原图预览（Blob 地址，与缩略图走同一条认证取图路径） -->
    <Teleport to="body">
      <div
        v-if="assetPreviewUrl"
        class="asset-preview-backdrop"
        role="dialog"
        aria-modal="true"
        aria-label="查看原图"
        @click="closeAssetPreview"
      >
        <img :src="assetPreviewUrl" alt="原图" @click.stop />
        <button type="button" class="asset-preview-close" aria-label="关闭原图" @click="closeAssetPreview">×</button>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
/* ChatView scoped 样式（向上翻页状态条 / 会话条 / 空态 / 建议矩阵 /
 * 渠道徽章 / 工具调用卡 / 统一确认卡） */
.history-edge {
  text-align: center;
  font-size: 11px;
  color: var(--text-dim);
  padding: 6px 0 10px;
  user-select: none;
}
/* 浮钮定位锚（.scroll-bottom-btn 本体样式在 style.css，absolute
 * 相对本区 → 固定输入区上方右侧，与 statusNotice 错层不遮挡） */
.chat-input-area { position: relative; }
.chat-library-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
  font-size: 12px;
  color: var(--text-dim);
}
.chat-library-label { white-space: nowrap; }
/* 选中库的说明：单行截断，完整内容在 title 里（不推动输入区高度） */
.chat-library-desc {
  margin: -2px 0 6px;
  font-size: 11px;
  color: var(--text-dim);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}
/* 缺对话模型的发送拦截说明（输入区上方一行；不挤占输入框高度预算） */
.chat-send-blocked {
  margin: 0 0 6px;
  font-size: 12px;
  color: var(--warn);
}
.chat-library-select {
  max-width: 220px;
  padding: 4px 8px;
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  background: var(--bg-input, transparent);
  color: var(--text-main);
  font-size: 12px;
}
/*  partial 回显：贴在输入框上沿的弱色单行（不占草稿） */
.chat-asr-partial {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 100%;
  margin-bottom: 4px;
  padding: 4px 10px;
  color: var(--text-soft);
  font-style: italic;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  pointer-events: none;
}
/* 平滑滚底（「平滑滚底」真实浏览器面）：暂停期（浮钮在场）容器启用
 * scroll-behavior，浮钮点击的 scrollTop 直写即平滑动画；jsdom 无布局面即时落底。
 * 恢复跟随后的流式滚底/历史翻页锚定直写不经本类，保持即时语义 */
.chat-follow-smooth { scroll-behavior: smooth; }
.chat-empty {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 0 24px;
}
.suggestions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  width: 100%;
  max-width: 520px;
}
/* 建议按钮蜜桃化样式在 style.css（.suggestion-btn），色值引主题变量 */
.status-notice {
  border-radius: 8px;
  background: var(--event-reminder-bg);
  border: 1px solid var(--event-reminder-border);
  color: var(--warn);
  font-size: 12px;
  padding: 6px 10px;
  margin-bottom: 8px;
}
.stream-caret {
  margin: 0;
  color: var(--accent);
  animation: cc-pulse 1.6s ease-in-out infinite;
}

/* 语音占位条（assets 消息回听入口——与 tool-call 卡同族的轻量条；
 * 色值引主题变量族——chip-accent/ch-web 蜜桃系） */
.voice-clip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  padding: 4px 12px;
  border-radius: 99px;
  border: 1px solid var(--chip-accent-border);
  background: var(--ch-web-bg);
  color: var(--accent);
  cursor: pointer;
  transition: all var(--dur-fast) var(--ease-soft);
}
.voice-clip:hover {
  color: var(--text-bright);
  border-color: var(--btn-hover-border);
}

/* 语音回放组（一句一资产 → 一个播放按钮；隐藏 audio 仅承载首个资产的自动播放，
 * 历史加载恒不自动播放——点击才拉流） */
.voice-replay-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  padding: 4px 12px;
  border-radius: 99px;
  border: 1px solid var(--chip-accent-border);
  background: var(--ch-web-bg);
  color: var(--accent);
  cursor: pointer;
  transition: all var(--dur-fast) var(--ease-soft);
}
.voice-replay-btn:hover {
  color: var(--text-bright);
  border-color: var(--btn-hover-border);
}
.voice-replay-btn:focus-visible { outline: 2px solid var(--focus-outline); outline-offset: 2px; }
.voice-replay-btn svg { flex-shrink: 0; }
.voice-replay-count { font-size: 11px; opacity: 0.72; }
.voice-replay-audio { display: none; }

/* 渠道标签 */
.channel-badge {
  display: inline-block;
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 4px;
  margin: 0 4px;
  vertical-align: middle;
}
.channel-badge.web { background: var(--ch-web-bg); color: var(--accent); }

/* 未完成回复标记：被停止/中断后按已展示文字落账的回复 */
.incomplete-badge {
  display: inline-block;
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 4px;
  margin: 0 4px;
  vertical-align: middle;
  background: var(--badge-warn-bg, var(--ch-web-bg));
  color: var(--warn, var(--text-muted));
}

/* 工具调用卡片（色值引用变量族——card/card-border/code 族） */
.tool-call-card {
  border: 1px solid var(--card-border);
  border-radius: 6px;
  background: var(--card-bg);
  overflow: hidden;
  cursor: pointer;
}
.tool-call-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px;
  cursor: pointer;
  font-size: 12px;
  color: var(--text-soft);
}
.tool-call-header:hover {
  background: var(--hover-wash);
}
.tool-expand-icon {
  margin-left: auto;
  color: var(--text-dim);
}
.tool-assets {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding: 0 10px 10px;
}

.tool-asset-link {
  display: block;
  padding: 0;
  border: 0;
  background: none;
  line-height: 0;
  cursor: zoom-in;
}

.asset-preview-backdrop {
  position: fixed;
  inset: 0;
  z-index: 300;
  display: grid;
  place-items: center;
  padding: 32px;
  background: rgba(6, 4, 12, 0.82);
  cursor: zoom-out;
}
.asset-preview-backdrop img {
  max-width: 92vw;
  max-height: 88vh;
  border-radius: 8px;
  box-shadow: 0 12px 48px rgba(0, 0, 0, 0.45);
  object-fit: contain;
  cursor: default;
}
.asset-preview-close {
  position: fixed;
  top: 18px;
  right: 22px;
  width: 36px;
  height: 36px;
  border: 1px solid rgba(255, 255, 255, 0.24);
  border-radius: 50%;
  background: rgba(18, 14, 28, 0.72);
  color: #fff;
  font-size: 22px;
  line-height: 1;
  cursor: pointer;
}

.tool-asset-thumb {
  max-width: 240px;
  max-height: 240px;
  border-radius: 6px;
  border: 1px solid var(--card-border);
  object-fit: contain;
}

.tool-call-body {
  padding: 8px 10px;
  border-top: 1px solid var(--border-soft);
}
.tool-section-label {
  font-size: 10px;
  color: var(--text-dim);
  margin-bottom: 2px;
  text-transform: uppercase;
}
.tool-pre {
  font-size: 11px;
  font-family: var(--font-mono);
  color: var(--code-text);
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 120px;
  overflow-y: auto;
  margin: 0 0 6px;
  padding: 4px 8px;
  background: var(--code-bg);
  border: 1px solid var(--code-border);
  border-radius: 4px;
}

/* 统一确认卡（状态色经 --cc-accent/--cc-tint/--cc-line 三变量贯穿；色源引用主题槽
 * 确认卡族 token，衍生值落 style.css 双槽「确认卡族」节） */
.confirm-card {
  --cc-accent: var(--accent);
  --cc-tint: var(--cc-wash);
  --cc-line: var(--cc-border);
  position: relative;
  margin-top: 10px;
  max-width: 560px;
  border-radius: 12px;
  overflow: hidden;
  background: var(--confirm-card-bg);
  border: 1px solid var(--border);
  backdrop-filter: blur(18px) saturate(1.12);
  box-shadow: var(--card-shadow);
}
.confirm-card::before {
  content: '';
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 3px;
  background: linear-gradient(180deg, var(--cc-accent), transparent 160%);
}
.cc-pending {
  box-shadow: var(--card-shadow), var(--cc-glow);
}
.cc-executed { --cc-accent: var(--success); --cc-tint: var(--cc-done-wash); --cc-line: var(--cc-done-border); }
.cc-rejected { --cc-accent: var(--text-dim); --cc-tint: var(--cc-wash); --cc-line: var(--border); }
.cc-expired, .cc-unknown { --cc-accent: var(--warn); --cc-tint: var(--cc-wash); --cc-line: var(--border); }
.cc-failed { --cc-accent: var(--danger); --cc-tint: var(--cc-wash); --cc-line: var(--border); }

.cc-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 14px 8px 16px;
}
.cc-icon {
  width: 28px;
  height: 28px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  flex-shrink: 0;
  color: var(--cc-accent);
  background: var(--cc-tint);
  border: 1px solid var(--cc-line);
}
.cc-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-bright);
  letter-spacing: 0.01em;
}
.cc-badge {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  font-weight: 500;
  padding: 3px 10px;
  border-radius: 99px;
  flex-shrink: 0;
  color: var(--cc-accent);
  background: var(--cc-tint);
  border: 1px solid var(--cc-line);
}
.cc-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--cc-accent);
}
.cc-pending .cc-dot { animation: cc-pulse 1.6s ease-in-out infinite; }
@keyframes cc-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

.cc-body {
  padding: 2px 14px 12px 16px;
  font-size: 13px;
  line-height: 1.75;
  color: var(--text-soft);
  white-space: pre-wrap;
  word-break: break-word;
}

.cc-result {
  margin: 2px 12px 12px 16px;
  padding: 8px 12px;
  border-radius: 8px;
  font-size: 12.5px;
  color: var(--cc-accent);
  background: var(--cc-tint);
  border: 1px solid var(--cc-line);
}

.cc-actions {
  display: flex;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 12px;
  border-top: 1px solid var(--border-soft);
  background: var(--cc-footer-bg);
}
/* 已提交待回执：整行提示，不遮挡重复提交按钮（服务端按提案幂等） */
.cc-hint {
  flex: 1 0 100%;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-dim);
}
.cc-btn {
  font-size: 12px;
  padding: 6px 16px;
  border-radius: 8px;
  border: 1px solid var(--btn-border);
  background: var(--btn-bg);
  color: var(--btn-text);
  cursor: pointer;
  font-weight: 500;
  box-shadow: var(--btn-shadow);
  transition: all var(--dur-fast) var(--ease-soft);
}
.cc-btn:hover {
  color: var(--btn-hover-text);
  border-color: var(--btn-hover-border);
  background: var(--btn-hover-bg);
}
.cc-btn.primary {
  color: var(--text-on-accent);
  background: var(--send-bg);
  border-color: var(--send-border);
  box-shadow: var(--send-shadow);
}
.cc-btn.primary:hover {
  color: var(--text-on-accent);
  background: var(--send-bg);
  border-color: var(--send-border);
  box-shadow: var(--send-hover-shadow);
}
.cc-btn.ghost {
  background: transparent;
  border-color: transparent;
  color: var(--text-dim);
  box-shadow: none;
}
.cc-btn.ghost:hover {
  color: var(--text-soft);
  background: var(--hover-wash);
  border-color: transparent;
}
.cc-btn:disabled { opacity: 0.4; cursor: not-allowed; }
.cc-btn:focus-visible { outline: 2px solid var(--focus-outline); outline-offset: 2px; }

/* 安排变更通知卡片（intention_notice 帧）：独立卡片，与确认卡同一视觉族；
 * 左侧留出头像列宽（32 + 间距 10），与消息内容列对齐 */
.intention-notice-card {
  margin: 0 0 12px 42px;
  max-width: min(560px, calc(100% - 42px));
}
.intention-notice-name {
  color: var(--text-bright);
  font-weight: 600;
}
.intention-notice-meta {
  margin-top: 2px;
  font-size: 12.5px;
  color: var(--text-dim);
}

/* 知识引用条：一排小条目，来源档/文件名/定位/摘录 */
.answer-citations {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.citation-item {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px;
  max-width: 100%;
  padding: 4px 10px;
  border-radius: 8px;
  font-size: 11.5px;
  color: var(--text-soft);
  background: var(--hover-wash);
  border: 1px solid var(--border-soft);
}
.citation-source { font-weight: 500; }
.citation-file { word-break: break-all; }
.citation-location { color: var(--text-dim); }
.citation-excerpt {
  flex-basis: 100%;
  color: var(--text-dim);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 减少动效降级（scoped 块内同特异性落地——全局段低特异性会被 scoped 基规则
 * 遮蔽）：.chat-follow-smooth 平滑滚底 smooth → auto；
 * cc-pulse 脉冲族动画类两档 → animation: none 静止 */
@media (prefers-reduced-motion: reduce) {
  .chat-follow-smooth { scroll-behavior: auto; }
  .cc-pulse, .cc-pending .cc-dot, .stream-caret { animation: none !important; }
}
</style>
