/**
 * stores/chat ——移动端对话状态机（全局时间线单窗/快照/流式/离线 outbox）。
 *
 * 产品口径：与用户只有一个连续对话窗，不提供多会话列表/新建对话。
 * 展示面 = GET /history 跨会话全局时间线（服务端为唯一真值）；
 * 发送仍落在"当前会话"（lastSessionId 恢复，没有则首条消息时自动建）。
 *
 * 数据一致性模型：
 * - 回前台 / WS 重连成功 / 发送落定 / 本轮收尾 → 全局时间线增量刷新，
 *   同时拉 GET /history/{sid} 作为当前会话快照（outbox 对账与运行态收口）；
 * - 发送先入本地 outbox（幂等键）再 POST /chat；网络类失败退避重试，
 *   重试前先对账（历史里已有该幂等键 = 已落账，不重发）——配合后端
 *   client_message_id 去重，断线/杀进程都不会产生重复或丢失的消息；
 * - WS 断线不重放（后端语义）：重连恢复用快照补齐断线窗口；
 *   收尾帧（done/run_state）丢失时，快照出现"晚于本轮开始"的 assistant
 *   消息即视为该轮已收尾，清掉流式草稿并复位运行态；
 * - 被停止/中断且已有文字的草稿不立即清掉：标"未完成"（pendingIncomplete）
 *   留在屏上，只由两种情况收口——快照里出现落账的未完成消息把它换掉，或
 *   停止确认之后才发出的快照确认这一轮没有落账；新一轮开始时让位。
 */
import { computed, reactive } from 'vue'
import { Preferences } from '@capacitor/preferences'

import {
  ApiError,
  createSession,
  getGlobalHistory,
  getHistoryAtAnchor,
  getHistoryRaw,
  getServerVersion,
  postChat,
  postInteractiveAction,
  stopChat,
  uploadImage,
  wsUrlFor,
} from '../api/client'
import type { GlobalHistoryPage } from '../api/client'
import { resetAssetCache } from '../api/assets'
import { normalizeHistory } from '../api/normalize'
import type { WireMessage } from '../api/normalize'
import { androidCompatibility, parseServerVersion } from '../core/compat'
import { mergeTranscript } from '../core/merge'
import type { DisplayEntry } from '../core/merge'
import { deliveredClientIds, parseOutbox, retryDelayMs, serverPartitionId } from '../core/outbox'
import type { OutboxEntry } from '../core/outbox'
import { newClientMessageId } from '../core/ids'
import { settings, updateSettings } from './settings'
import { chatSendBlocked, noteChatModelMissing, refreshSetupStatus, resetSetup } from './setup'
import { loadBrand } from './brand'
import { StreamConnection, isConfirmStatus } from '../ws/stream'
import type { ConfirmStatus, StreamCloseInfo, StreamStatus } from '../ws/stream'

export interface ConfirmCardState {
  id: string
  /** 提交确认时原样带回（契约 §3.1）。 */
  proposalId: string
  scene: string
  question: string
  options: string[]
  /** 终态；null = 仍待用户操作或等待服务端回执。 */
  status: ConfirmStatus | null
  message: string
  /** POST 已发出、还没拿到回执（同一时刻只允许一次提交）。 */
  pending: boolean
}

export interface ChatState {
  booted: boolean
  currentSid: string
  /** 全局时间线（展示面，升序：旧→新）。 */
  timeline: WireMessage[]
  timelineHasMore: boolean
  /** GET /history 的 next_before（不透明游标；新服务端）。 */
  timelineCursor: string
  /** 兼容窗口：旧服务端没有 next_before 时用 oldest_ts/oldest_id 翻页。 */
  timelineCursorTs: string
  timelineCursorId: string
  /** 当前会话快照（仅对账/收口，不直接展示）。 */
  serverMessages: WireMessage[]
  streaming: boolean
  streamingText: string
  /** 草稿来自被停止/中断的未完成回复，等快照收口。 */
  pendingIncomplete: boolean
  status: StreamStatus
  authError: boolean
  banner: string
  running: boolean
  runTurnRef: string
  confirmCard: ConfirmCardState | null
  confirmBusy: boolean
  confirmError: string
  /** 本轮 emotion 帧（末位内容帧）；本轮只留存，形象渲染后续接入。 */
  lastEmotion: string
  /** 斜杠命令结果（服务端 command 帧，命令本身不落 message）。 */
  commandNotices: CommandNotice[]
  outbox: OutboxEntry[]
  /** 服务端要求的最低客户端版本高于本机时非空：阻断发送并提示升级。 */
  compatBlock: { requiredVersion: string; currentVersion: string } | null
  imageUploading: boolean
  /** 窗口被搜索结果跳到旧消息（显示「回到最新」；回最新后复位）。 */
  jumpedAway: boolean
  /** 当前窗口之上还有更新的消息（服务端 has_newer；驱动「回到最新」显形）。 */
  hasNewer: boolean
}

export interface CommandNotice {
  id: string
  name: string
  summary: string
}

export const chat = reactive<ChatState>({
  booted: false,
  currentSid: '',
  timeline: [],
  timelineHasMore: false,
  timelineCursor: '',
  timelineCursorTs: '',
  timelineCursorId: '',
  serverMessages: [],
  streaming: false,
  streamingText: '',
  pendingIncomplete: false,
  status: 'closed',
  authError: false,
  banner: '',
  running: false,
  runTurnRef: '',
  confirmCard: null,
  confirmBusy: false,
  confirmError: '',
  lastEmotion: '',
  commandNotices: [],
  outbox: [],
  compatBlock: null,
  imageUploading: false,
  jumpedAway: false,
  hasNewer: false,
})

export const transcript = computed<DisplayEntry[]>(() =>
  mergeTranscript(
    chat.timeline,
    chat.outbox.filter((entry) => entry.sessionId === chat.currentSid),
    chat.streamingText,
    chat.pendingIncomplete,
  ),
)

export const hasPendingOutbox = computed(() =>
  chat.outbox.some(
    (entry) => entry.sessionId === chat.currentSid && (entry.state === 'pending' || entry.state === 'sending'),
  ),
)

// ── 内部句柄 ──

const OUTBOX_KEY = 'mobile.outbox'
/** 服务端版本检查在飞去重（一次连接只查一次，失败不阻断）。 */
let compatInFlight: Promise<void> | null = null
let commandNoticeSeq = 0

/** 待发队列按服务器地址 + 令牌分区：切换服务器不会把旧消息发到新服务器。 */
function outboxStorageKey(): string {
  return `${OUTBOX_KEY}.${serverPartitionId(settings.serverBase, settings.apiToken)}`
}

let connection: StreamConnection | null = null
let lastStreamStatus: StreamStatus = 'closed'
/** 最近一条关闭码提示；连上后只清自己写的那条，不误清其他横幅。 */
let closeNotice = ''
const refreshInFlightBySession = new Map<string, Promise<void>>()
let lastRefreshAt = 0
let flushInFlight = false
let retryTimer: ReturnType<typeof setTimeout> | null = null
let finalizeTimer: ReturnType<typeof setTimeout> | null = null
let streamStartedAt = 0
let runStartedAt = 0
/** 历史快照请求的序号：每次发起（await 之前）自增。 */
let snapshotSeq = 0
/** 停止/中断被确认时已发出的最大请求序号。序号不大于它的快照是在确认之前发出的，
 *  服务端当时可能还没落账，证明不了"没有回复"；只有之后发出的快照才行。 */
let stopConfirmedSeq = 0
/** 草稿待确认期间，快照刷新失败后的退避重试（次数有上限）。 */
let settleRetryTimer: ReturnType<typeof setTimeout> | null = null
let settleRetryCount = 0
const SETTLE_RETRY_DELAYS_MS = [2000, 4000, 8000, 16000, 32000]

// ── outbox 持久化 ──

async function readOutbox(): Promise<OutboxEntry[]> {
  try {
    const result = await Preferences.get({ key: outboxStorageKey() })
    return parseOutbox(result.value ?? null)
  } catch {
    return []
  }
}

async function persistOutbox(): Promise<void> {
  // 先同步取键：异步写入期间即使设置变了，也只落到写入时的那个分区
  const key = outboxStorageKey()
  try {
    await Preferences.set({ key, value: JSON.stringify(chat.outbox) })
  } catch {
    /* 存储不可用：内存态继续（重启丢待发，幂等键避免重复——只是未发的不再重试） */
  }
}

function replaceOutbox(next: OutboxEntry[]): void {
  chat.outbox = next
  void persistOutbox()
}

// ── 启动/连接 ──

export async function bootChat(): Promise<void> {
  if (chat.booted) return
  chat.booted = true
  chat.outbox = await readOutbox()
  if (!settings.serverBase) return
  await reloadAll()
}

/** 设置（服务器/令牌）变更后重建连接与数据面。 */
export async function reloadAll(): Promise<void> {
  disposeStream()
  resetAssetCache()
  timelineGeneration += 1
  timelineInFlight = null
  timelineInitialized = false
  chat.timeline = []
  chat.timelineHasMore = false
  chat.timelineCursor = ''
  chat.timelineCursorTs = ''
  chat.timelineCursorId = ''
  chat.serverMessages = []
  chat.streaming = false
  chat.streamingText = ''
  chat.pendingIncomplete = false
  chat.confirmCard = null
  chat.confirmBusy = false
  chat.confirmError = ''
  chat.lastEmotion = ''
  closeNotice = ''
  chat.commandNotices = []
  chat.compatBlock = null
  chat.imageUploading = false
  chat.jumpedAway = false
  chat.hasNewer = false
  chat.authError = false
  chat.banner = ''
  chat.running = false
  chat.runTurnRef = ''
  streamStartedAt = 0
  runStartedAt = 0
  stopConfirmedSeq = 0
  clearSettleRetry()
  chat.currentSid = ''
  // 待发队列属于某个服务器分区：只恢复当前分区的，旧分区的原样留在旧分区
  chat.outbox = await readOutbox()
  resetSetup()
  if (!settings.serverBase) return
  void loadBrand()
  void checkServerCompatibility()
  // 启动/切换连接后拉一次模型配置状态（缺失只在对话页做只读提示）
  void refreshSetupStatus()
  // 单窗口径：不枚举会话，恢复最后一次会话；没有则首条消息时自动建会话
  const restored = settings.lastSessionId || newestPendingSessionId()
  if (restored) {
    chat.currentSid = restored
    if (settings.lastSessionId !== restored) void updateSettings({ lastSessionId: restored })
    connectStream()
  }
  await Promise.all([refreshTimeline(), restored ? refreshHistory() : Promise.resolve()])
  void flushOutbox()
}

// ── 全局时间线（展示面） ──

const TIMELINE_PAGE_SIZE = 50

let timelineInFlight: Promise<void> | null = null
let timelineInitialized = false
let timelineGeneration = 0
let loadingOlderTimeline = false

/** 拉最新一页并合并进全局时间线（已加载的更早分页保留）。 */
export function refreshTimeline(): Promise<void> {
  if (!settings.serverBase) return Promise.resolve()
  if (timelineInFlight) return timelineInFlight
  const generation = timelineGeneration
  const request = (async () => {
    try {
      const page = await getGlobalHistory(TIMELINE_PAGE_SIZE)
      if (generation !== timelineGeneration) return
      const ascending = normalizeHistory(page).slice().reverse()
      if (!timelineInitialized) {
        chat.timeline = ascending
        chat.timelineHasMore = page.has_more === true
        applyTimelineCursor(page, ascending)
        timelineInitialized = true
        // 首页 = 窗底最新：不再有「更新的消息」
        chat.hasNewer = false
      } else {
        mergeTimeline(ascending)
      }
      settleFromTimeline()
      chat.authError = false
      chat.banner = '' // 连通恢复：过期错误横幅不再停留
    } catch (error) {
      if (generation === timelineGeneration) handleApiError(error)
    } finally {
      if (generation === timelineGeneration) timelineInFlight = null
    }
  })()
  timelineInFlight = request
  return request
}

/** 向上加载更早一页；返回是否新增了条目（调用方据此做滚动锚定）。 */
export async function loadOlderTimeline(): Promise<boolean> {
  if (loadingOlderTimeline || !chat.timelineHasMore) return false
  // 新服务端用不透明游标；旧服务端没有 next_before 时退回 before_ts/before_id
  const cursor = chat.timelineCursor
  const legacyTs = chat.timelineCursorTs
  if (!cursor && !legacyTs) return false
  loadingOlderTimeline = true
  const generation = timelineGeneration
  try {
    const page = cursor
      ? await getGlobalHistory(TIMELINE_PAGE_SIZE, '', '', cursor)
      : await getGlobalHistory(TIMELINE_PAGE_SIZE, legacyTs, chat.timelineCursorId)
    if (generation !== timelineGeneration) return false
    const older = normalizeHistory(page).slice().reverse()
    const known = new Set(chat.timeline.map((message) => message.eventId))
    const additions = older.filter((message) => !known.has(message.eventId))
    if (!additions.length) {
      chat.timelineHasMore = false
      return false
    }
    chat.timeline = [...additions, ...chat.timeline]
    applyTimelineCursor(page, additions)
    chat.timelineHasMore = page.has_more === true
    // 插入了更旧的条目：窗口之上一定有更新（新服务端给 has_newer，旧服务端按语义推定为真）
    chat.hasNewer = page.has_newer !== false
    return true
  } catch (error) {
    if (generation === timelineGeneration) handleApiError(error)
    return false
  } finally {
    loadingOlderTimeline = false
  }
}

function mergeTimeline(incoming: WireMessage[]): void {
  if (!incoming.length) return
  const known = new Set(chat.timeline.map((message) => message.eventId))
  const additions = incoming.filter((message) => !known.has(message.eventId))
  if (!additions.length) return
  chat.timeline = [...chat.timeline, ...additions].sort(compareTimeline)
}

function compareTimeline(a: WireMessage, b: WireMessage): number {
  if (a.ts === b.ts) return a.eventId.localeCompare(b.eventId)
  return a.ts.localeCompare(b.ts)
}

function applyTimelineCursor(page: GlobalHistoryPage, oldestAscending: WireMessage[]): void {
  chat.timelineCursor =
    typeof page.next_before === 'string' ? page.next_before : ''
  // 兼容窗口：旧服务端没有 next_before，保留 oldest_ts/oldest_id 翻页
  const oldest = oldestAscending[0]
  chat.timelineCursorTs =
    typeof page.oldest_ts === 'string' ? page.oldest_ts : (oldest?.ts ?? '')
  chat.timelineCursorId =
    typeof page.oldest_id === 'string' ? page.oldest_id : (oldest?.eventId ?? '')
}

/** 搜索跳转：以锚点为页最新端替换时间线（锚点及其更旧），旧消息往上仍可继续翻。
 *  返回是否成功（失败保留原窗口并给横幅，不留空白）。 */
export async function jumpToAnchor(anchor: string): Promise<boolean> {
  if (!settings.serverBase || !anchor) return false
  const generation = timelineGeneration
  try {
    const page = await getHistoryAtAnchor(anchor, TIMELINE_PAGE_SIZE)
    if (generation !== timelineGeneration) return false
    const ascending = normalizeHistory(page).slice().reverse()
    chat.timeline = ascending
    chat.timelineHasMore = page.has_more === true
    applyTimelineCursor(page, ascending)
    timelineInitialized = true
    chat.jumpedAway = true
    chat.hasNewer = page.has_newer !== false
    return true
  } catch (error) {
    handleApiError(error)
    return false
  }
}

/** 回到最新：清掉锚点视图，重拉最新一页（替换而非合并）。 */
export async function backToLatest(): Promise<void> {
  chat.jumpedAway = false
  chat.hasNewer = false
  timelineInitialized = false
  chat.timeline = []
  chat.timelineHasMore = false
  await refreshTimeline()
}

/** 发送前的窗口前置：窗口停在旧消息页时先回到最新，避免新消息落进时间线中段
 *  （服务端按最新落账，旧页再刷新就会看到永久缺口）。 */
async function ensureLatestWindow(): Promise<void> {
  if (chat.jumpedAway || chat.hasNewer) await backToLatest()
}

// ── 当前会话快照（对账/收口，不直接展示） ──

export function refreshHistory(): Promise<void> {
  const sid = chat.currentSid
  if (!sid) return Promise.resolve()
  const existing = refreshInFlightBySession.get(sid)
  if (existing) return existing
  const request = (async () => {
    const requestedSeq = ++snapshotSeq // 发起时取号（先于 await）：区分"停止之前发出的请求"
    let predatesStop = false
    try {
      const raw = await getHistoryRaw(sid)
      if (chat.currentSid !== sid) return
      const messages = normalizeHistory(raw)
      chat.serverMessages = messages
      // 当前会话快照也并入展示面：全局时间线拉取滞后/失败时回复不缺席
      mergeTimeline(messages)
      chat.authError = false
      chat.banner = '' // 连通恢复：过期错误横幅不再停留
      lastRefreshAt = Date.now()
      // 出队判定：快照已含幂等键 = 服务端已落账
      const delivered = deliveredClientIds(messages)
      const next = chat.outbox.filter(
        (entry) => !(entry.sessionId === sid && delivered.has(entry.clientMessageId)),
      )
      if (next.length !== chat.outbox.length) replaceOutbox(next)
      settleFromSnapshot(messages, requestedSeq)
      // 草稿仍在等，而这份快照是停止确认之前发出的（常见于停止自己的刷新并入了在途的旧请求）：
      // 它证明不了"没有回复"，到达后补发一次新的
      predatesStop = chat.pendingIncomplete && requestedSeq <= stopConfirmedSeq
    } catch (error) {
      if (chat.currentSid === sid) {
        handleApiError(error)
        scheduleSettleRetry()
      }
    } finally {
      refreshInFlightBySession.delete(sid)
    }
    if (predatesStop) void refreshHistory()
  })()
  refreshInFlightBySession.set(sid, request)
  return request
}

/** 快照收口：出现"晚于本轮开始"的 assistant 消息 → 该轮已收尾。
 *  覆盖两种断线形态：①流式残片在场（done 帧丢失）；②收尾帧全丢
 *  （无任何 chunk 时 running 也要复位，停止按钮不得悬挂）。
 *  未完成草稿（pendingIncomplete）额外走自己的收口分支：快照里已有本轮落账的未完成
 *  回复（不必是最后一条），或停止确认之后才发出的快照里仍没有本轮的 assistant 消息，
 *  说明这轮确实没有落账（未完成回复一定非空才会落账，空白草稿在
 *  收尾时就已直接清空）。 */
function settleFromSnapshot(messages: WireMessage[], requestedSeq: number): void {
  const started = Math.max(streamStartedAt, runStartedAt)
  if (!started) return
  if (!chat.running && !chat.streamingText) return
  const last = messages[messages.length - 1]
  if (last && isReplySince(last, started)) {
    resetRunState()
    return
  }
  // 待确认草稿的收口分支：不得动正在进行的运行（running 时草稿早已让位）。
  // ① 快照里已有本轮落账的未完成回复——不一定是最后一条（他端可能紧接着又问了一句），
  //    只有本轮自己的停止/中断才会落 incomplete 的 assistant 消息，别处落账的不会触发；
  // ② 停止确认之后才发出的快照里没有本轮的 assistant 消息：这轮确实没有落账。
  if (!chat.pendingIncomplete || chat.running) return
  const persisted = messages.some((message) => message.incomplete === true && isReplySince(message, started))
  if (persisted || snapshotConfirmsNoReply(messages, started, requestedSeq)) {
    resetRunState()
  }
}

/** 这条消息是不是本轮开始之后落账的 assistant 回复。 */
function isReplySince(message: WireMessage, started: number): boolean {
  if (message.role !== 'assistant') return false
  const ts = Date.parse(message.ts)
  return !Number.isNaN(ts) && ts >= started
}

/** 快照里没有本轮开始之后新落账的 assistant 消息，且这份快照是在"停止/中断
 *  已确认"之后才发出的，才说明这一轮确实没有落账。判断"之后"用请求序号，
 *  不能用响应处理时刻或消息时间戳：停止之前发出、停止之后才返回的旧请求，
 *  服务端回答它时可能还没落账；刚停止就拿消息时间戳比较也会误判。 */
function snapshotConfirmsNoReply(messages: WireMessage[], started: number, requestedSeq: number): boolean {
  if (requestedSeq <= stopConfirmedSeq) return false
  return !messages.some((message) => isReplySince(message, started))
}

/** 全局时间线先于会话快照返回：已不在流式输出的草稿（停止/中断待确认，或成功
 *  收尾等快照换）若在时间线里已有本轮落账的 assistant 消息，就地收口，
 *  避免两个气泡并存到会话快照返回。进行中的运行不看时间线（它跨会话）；待确认的
 *  草稿只认本轮自己落账的未完成回复。 */
function settleFromTimeline(): void {
  if (chat.running || chat.streaming || !chat.streamingText) return
  const started = Math.max(streamStartedAt, runStartedAt)
  if (!started) return
  // 时间线跨会话：待确认的草稿只认本轮自己落账的未完成回复；别的会话落账的
  // assistant 消息（接力投递等）不是它的回复，不能让草稿提前让位
  const own = (message: WireMessage): boolean =>
    isReplySince(message, started) && (!chat.pendingIncomplete || message.incomplete === true)
  if (chat.timeline.some(own)) resetRunState()
}

/** 清掉草稿和它的全部待确认/计时标记（不动运行态）。 */
function clearDraft(): void {
  chat.streamingText = ''
  chat.pendingIncomplete = false
  streamStartedAt = 0
  runStartedAt = 0
  stopConfirmedSeq = 0
  clearSettleRetry()
}

function resetRunState(): void {
  chat.streaming = false
  chat.running = false
  chat.runTurnRef = ''
  clearDraft()
  clearFinalizeTimer()
}

/** 新一轮开始（发送被接受，或收到新一轮的首个 delta）：上一轮收尾后还留在屏幕上的
 *  草稿——停止/中断待确认的，或成功收尾等快照换的——让位，落账的消息随刷新到达；
 *  上一轮的兜底清屏计时也一并取消，不能落到新一轮头上。进行中的草稿不动。 */
function dropLeftoverDraft(): void {
  clearFinalizeTimer()
  if (chat.streaming || !chat.streamingText) return
  clearDraft()
}

/** 草稿待确认期间快照刷新失败：按退避重试，次数有上限（到上限后草稿留着，
 *  等回前台/重连/下一次发送再刷新）。 */
function scheduleSettleRetry(): void {
  if (!chat.pendingIncomplete || settleRetryTimer !== null) return
  if (settleRetryCount >= SETTLE_RETRY_DELAYS_MS.length) return
  const delay = SETTLE_RETRY_DELAYS_MS[settleRetryCount]
  settleRetryCount += 1
  settleRetryTimer = setTimeout(() => {
    settleRetryTimer = null
    if (chat.pendingIncomplete) void refreshHistory()
  }, delay)
}

function clearSettleRetry(): void {
  if (settleRetryTimer !== null) {
    clearTimeout(settleRetryTimer)
    settleRetryTimer = null
  }
  settleRetryCount = 0
}

function maybeRefreshAfterRemoteDelta(): void {
  if (chat.running || hasPendingOutbox.value) return
  if (Date.now() - lastRefreshAt < 1500) return
  void refreshHistory()
  void refreshTimeline()
}

// ── 发送（outbox + 幂等） ──

const UPGRADE_HINT = '当前客户端版本低于服务器要求，请先升级 App 再发送'

/** 当前分区还有多少条未发送完成的消息（pending / sending）。 */
export function unsentOutboxCount(): number {
  return chat.outbox.filter(
    (entry) => entry.state === 'pending' || entry.state === 'sending',
  ).length
}

/** 当前会话缺失时分配一个并接上下行流；失败返回空串。 */
async function ensureSession(): Promise<string> {
  if (chat.currentSid) return chat.currentSid
  try {
    const sid = await createSession()
    chat.currentSid = sid
    await updateSettings({ lastSessionId: sid })
    connectStream()
    return sid
  } catch (error) {
    handleApiError(error)
    return ''
  }
}

export async function sendMessage(text: string): Promise<void> {
  const trimmed = text.trim()
  if (!trimmed) return
  // 缺对话模型：界面已禁用发送，这里兜底不再入队（原因由顶部只读提示说明）
  if (chatSendBlocked.value) return
  if (chat.compatBlock) {
    chat.banner = UPGRADE_HINT
    return
  }
  await ensureLatestWindow()
  const sid = await ensureSession()
  if (!sid) return
  const entry: OutboxEntry = {
    clientMessageId: newClientMessageId(),
    sessionId: sid,
    text: trimmed,
    createdAt: nowISO(),
    attempts: 0,
    state: 'pending',
  }
  replaceOutbox([...chat.outbox, entry])
  void flushOutbox()
}

/** 发图：走既有上传通路 POST /images（服务端转写后落账 user message）。 */
export async function sendImage(file: File): Promise<void> {
  if (!file) return
  if (chat.compatBlock) {
    chat.banner = UPGRADE_HINT
    return
  }
  if (chat.imageUploading) return
  await ensureLatestWindow()
  const sid = await ensureSession()
  if (!sid) return
  chat.imageUploading = true
  try {
    await uploadImage(sid, file)
    chat.banner = ''
    scheduleRefresh(250)
  } catch (error) {
    handleApiError(error)
  } finally {
    chat.imageUploading = false
  }
}

/** 重试一条 failed（400 等显式拒绝）的待发消息。 */
export function retryFailed(clientMessageId: string): void {
  replaceOutbox(
    chat.outbox.map((entry) =>
      entry.clientMessageId === clientMessageId
        ? { ...entry, state: 'pending', attempts: 0 }
        : entry,
    ),
  )
  void flushOutbox()
}

/** 丢弃一条 failed 的待发消息。 */
export function discardFailed(clientMessageId: string): void {
  replaceOutbox(chat.outbox.filter((entry) => entry.clientMessageId !== clientMessageId))
}

export async function flushOutbox(): Promise<void> {
  if (flushInFlight) return
  if (!settings.serverBase) return
  if (chat.compatBlock) return
  flushInFlight = true
  clearRetryTimer()
  try {
    // 逐条串行（含其他会话积压——回复落对方会话，历史各自补齐）
    for (const snapshot of [...chat.outbox]) {
      const entry = chat.outbox.find((item) => item.clientMessageId === snapshot.clientMessageId)
      if (!entry || entry.state === 'failed' || entry.state === 'sent') continue
      if (chat.authError) break
      try {
        // 曾经尝试过（可能是响应丢失的"未知结果"）：先对账再决定是否重发
        if (entry.attempts > 0 && (await alreadyDelivered(entry))) {
          replaceOutbox(chat.outbox.filter((item) => item.clientMessageId !== entry.clientMessageId))
          continue
        }
        markState(entry.clientMessageId, 'sending')
        const result = await postChat({
          session_id: entry.sessionId,
          text: entry.text,
          client_message_id: entry.clientMessageId,
        })
        if (entry.text.startsWith('/')) {
          // 斜杠命令不落 message：服务端受理后立即出队，结果经 command 帧显示
          removeEntry(entry.clientMessageId)
          continue
        }
        markState(entry.clientMessageId, 'sent')
        if (entry.sessionId === chat.currentSid) {
          dropLeftoverDraft() // 新一轮开始：上一轮留在屏上的草稿让位
          if (result.turn_ref) {
            chat.runTurnRef = result.turn_ref
            chat.running = true
          }
          runStartedAt = Date.now()
          scheduleRefresh(250)
        } else {
          // 非当前会话的积压：直接移除（响应对应会话历史快照已可证），
          // 全局时间线仍要刷新一次让该会话的落账可见
          removeEntry(entry.clientMessageId)
          scheduleTimelineRefresh(250)
        }
      } catch (error) {
        if (error instanceof ApiError && error.kind === 'http' && error.status === 400) {
          markState(entry.clientMessageId, 'failed')
          continue
        }
        if (error instanceof ApiError && (error.kind === 'auth' || error.kind === 'server-config')) {
          markState(entry.clientMessageId, 'pending')
          bumpAttempt(entry.clientMessageId)
          handleApiError(error)
          break
        }
        // 503 model_not_configured：服务端没受理，不按网络错误重试；本条标 failed 等用户
        // 手动重试（同一幂等键，重发也不会产生第二条用户消息）
        if (error instanceof ApiError && error.kind === 'model-config') {
          markState(entry.clientMessageId, 'failed')
          handleApiError(error)
          break
        }
        // 网络类失败：记一次尝试，按阶梯退避重试（下次先对账）
        markState(entry.clientMessageId, 'pending')
        bumpAttempt(entry.clientMessageId)
        scheduleRetry(retryDelayMs(entry.attempts + 1))
        break
      }
    }
  } finally {
    flushInFlight = false
  }
}

async function alreadyDelivered(entry: OutboxEntry): Promise<boolean> {
  try {
    const raw = await getHistoryRaw(entry.sessionId)
    const messages = normalizeHistory(raw)
    if (deliveredClientIds(messages).has(entry.clientMessageId)) {
      if (entry.sessionId === chat.currentSid) {
        chat.serverMessages = messages
        mergeTimeline(messages)
      }
      return true
    }
    return false
  } catch {
    // 对账请求本身失败：按"未投递"处理，继续重发（幂等键兜底不重复）
    return false
  }
}

function markState(clientMessageId: string, state: OutboxEntry['state']): void {
  replaceOutbox(
    chat.outbox.map((entry) =>
      entry.clientMessageId === clientMessageId ? { ...entry, state } : entry,
    ),
  )
}

function bumpAttempt(clientMessageId: string): void {
  replaceOutbox(
    chat.outbox.map((entry) =>
      entry.clientMessageId === clientMessageId
        ? { ...entry, attempts: entry.attempts + 1 }
        : entry,
    ),
  )
}

function removeEntry(clientMessageId: string): void {
  replaceOutbox(chat.outbox.filter((entry) => entry.clientMessageId !== clientMessageId))
}

// ── 语音通话 ──

/** 通话与文字共用当前会话；没有会话时先分配并接上既有下行流。 */
export async function ensureVoiceCallSession(): Promise<string> {
  if (chat.currentSid) return chat.currentSid
  try {
    const sid = await createSession()
    chat.currentSid = sid
    await updateSettings({ lastSessionId: sid })
    connectStream()
    return sid
  } catch (error) {
    handleApiError(error)
    throw error
  }
}

/** 通话中的落账由独立下行连接接收；历史快照负责最终权威文本与资产。 */
export function refreshVoiceCallConversation(): void {
  if (chat.currentSid) {
    void refreshHistory()
    void refreshTimeline()
  }
}

// ── 停止 ──

export async function stopCurrentRun(): Promise<void> {
  if (!chat.currentSid) return
  try {
    await stopChat(chat.currentSid, chat.runTurnRef || undefined)
  } catch (error) {
    if (error instanceof ApiError && (error.kind === 'auth' || error.kind === 'server-config')) {
      handleApiError(error)
    }
    /* 409 无活动运行等：保持现状，终态以 run_state/快照为准 */
  }
}

// ── WS 流 ──

function connectStream(): void {
  const sid = chat.currentSid
  if (!sid || !settings.serverBase) return
  disposeStream()
  const url = wsUrlFor(settings.serverBase, settings.apiToken, sid)
  connection = new StreamConnection(url, {
    onStatus: (status) => {
      const previous = lastStreamStatus
      lastStreamStatus = status
      chat.status = status
      if (status === 'open') {
        if (closeNotice && chat.banner === closeNotice) {
          chat.banner = ''
          closeNotice = ''
        }
        void flushOutbox()
        // 重连后补拉模型配置状态：服务端在断线期间配置好也能立即收起提示
        void refreshSetupStatus()
        if (previous === 'reconnecting') {
          // 断线窗口用快照补齐（WS 不重放）
          void refreshHistory()
          void refreshTimeline()
        }
      }
    },
    onDelta: (delta) => {
      if (!chat.streaming) {
        // 新一轮的首个 delta：上一轮留在屏上的草稿让位，新文字不并入旧文字
        dropLeftoverDraft()
        // 他端发起的回合：先拉快照补用户消息（节流；本端发送中不打扰）
        maybeRefreshAfterRemoteDelta()
      }
      if (!chat.streamingText) streamStartedAt = Date.now()
      chat.streaming = true
      chat.streamingText += delta
    },
    onDone: () => finalizeTurn(),
    onRunState: (event) => {
      if (event.state === 'completed' || event.state === 'failed' || event.state === 'cancelled') {
        finalizeTurn(event.state)
      }
    },
    onConfirmRequest: (event) => {
      chat.confirmError = ''
      chat.confirmBusy = false
      chat.confirmCard = {
        id: event.id,
        proposalId: event.proposalId,
        scene: event.scene,
        question: event.question,
        options: event.options,
        status: null,
        message: '',
        pending: false,
      }
    },
    onConfirmResult: (event) => {
      applyConfirmResult(event.proposalId, event.status, event.message)
    },
    onEmotion: (event) => {
      // 本轮不做形象渲染：只留存标签，收尾后供形象页/后续版本使用。
      chat.lastEmotion = event.label
    },
    onCommand: (event) => {
      commandNoticeSeq += 1
      chat.commandNotices = [
        ...chat.commandNotices.slice(-4),
        { id: `cmd-${commandNoticeSeq}`, name: event.name, summary: event.summary },
      ]
    },
    onUserMessage: (event) => {
      // 他端实时语音落账投影：并入展示面与当前会话快照（eventId 去重）
      const message: WireMessage = {
        eventId: event.eventId,
        ts: event.ts,
        role: 'user',
        content: event.content,
      }
      if (!chat.serverMessages.some((item) => item.eventId === message.eventId)) {
        chat.serverMessages = [...chat.serverMessages, message]
      }
      mergeTimeline([message])
    },
    onAuthFailed: () => {
      chat.authError = true
      chat.banner = '访问令牌被服务端拒绝（4401），请在设置中更新令牌'
      chat.status = 'closed'
    },
    onClosed: (info: StreamCloseInfo) => {
      closeNotice = info.message
      chat.banner = info.willRetry
        ? info.message
        : `${info.message}；请稍后重试，或检查服务端版本与配置`
      if (!info.willRetry) chat.status = 'closed'
    },
  })
  connection.connect()
}

function disposeStream(): void {
  connection?.dispose()
  connection = null
  lastStreamStatus = 'closed'
  chat.status = 'closed'
  clearFinalizeTimer()
}

function finalizeTurn(state?: string): void {
  chat.streaming = false
  chat.running = false
  chat.runTurnRef = ''
  if (state === 'cancelled' || state === 'failed') {
    if (!chat.streamingText.trim()) {
      // 空白草稿：直接清掉（没有可落账的文字）
      clearDraft()
      clearFinalizeTimer()
      return
    }
    // 非空白：已展示的文字留着（被停止/中断且非空会落
    // 一条 incomplete 回复），标记未完成，等快照换成权威消息或确认没有
    // 落账再清；保留 streamStartedAt/runStartedAt 供 settleFromSnapshot 判定，
    // 并记下此刻已发出的请求序号：更早发出的快照证明不了"没有落账"。
    chat.pendingIncomplete = true
    stopConfirmedSeq = snapshotSeq
    clearSettleRetry()
    scheduleRefresh(250)
    clearFinalizeTimer()
    return
  }
  // 成功收尾：草稿留到快照确认权威文本（避免闪空），并设兜底清屏
  scheduleRefresh(250)
  // 真实帧序是 run_state 先、done 后：草稿此时已是待确认的未完成回复，
  // 只能由快照换掉或确认没有落账，兜底计时不得清它
  if (chat.pendingIncomplete) return
  clearFinalizeTimer()
  finalizeTimer = setTimeout(() => {
    finalizeTimer = null
    clearDraft()
  }, 4000)
}

export function dismissConfirmCard(): void {
  chat.confirmCard = null
  chat.confirmError = ''
}

/** 终态文案（服务端 message 缺失时的兜底；正常以服务端中文为准）。 */
export function confirmStatusMessage(status: ConfirmStatus): string {
  switch (status) {
    case 'executed': return '已确认并执行。'
    case 'rejected': return '已拒绝，未执行任何改动。'
    case 'expired': return '确认已超时，未执行任何改动。'
    case 'failed': return '已确认，但执行失败。'
    case 'unknown': return '这条确认已失效或无法配对，未执行任何改动。'
  }
}

export function confirmStatusLabel(status: ConfirmStatus): string {
  switch (status) {
    case 'executed': return '已完成'
    case 'rejected': return '已拒绝'
    case 'expired': return '已失效'
    case 'failed': return '执行失败'
    case 'unknown': return '无法确认'
  }
}

/**
 * 把终态写到匹配的确认卡（按 proposal_id，回退 id）。
 * 幂等：同一状态重复到达只更新一次；后到的不同终态覆盖先到（契约 §7）。
 * 匹配不上（旧卡已关闭/换了一条提案）静默忽略，不弹提示。
 */
function applyConfirmResult(proposalId: string, status: ConfirmStatus, message: string): void {
  const card = chat.confirmCard
  if (!card) return
  if (card.proposalId !== proposalId && card.id !== proposalId) return
  const text = message || confirmStatusMessage(status)
  if (card.status === status && card.message === text) return
  chat.confirmCard = { ...card, status, message: text, pending: false }
  chat.confirmBusy = false
  chat.confirmError = ''
}

/**
 * 高危操作确认：经 POST /chat 的 interactive_action 回传（与文字消息同一端点）。
 * 契约要求以服务端回执为准，不因 POST 成功就收起卡片：
 * - 响应体带 `confirm`（WS 断线兜底）→ 按终态显示结果；
 * - 响应体没有 `confirm`（旧服务端/非确认形态）→ 卡片保持待回执，等 WS
 *   confirm_result；用户可再次提交（服务端幂等，返回原终态）。
 * 请求失败保留卡片与卡内提示，用户可重试。
 */
export async function respondConfirm(accepted: boolean): Promise<void> {
  const card = chat.confirmCard
  if (!card || chat.confirmBusy) return
  // 已有终态：按钮已隐藏，这里再兜一层，避免重复提交。
  if (card.status) return
  if (!chat.currentSid) {
    chat.confirmError = '会话尚未建立，暂时无法发送确认'
    return
  }
  chat.confirmBusy = true
  chat.confirmError = ''
  chat.confirmCard = { ...card, pending: true, message: '' }
  try {
    const result = await postInteractiveAction(chat.currentSid, card.proposalId || card.id, accepted)
    const receipt = result?.confirm
    const status = receipt && isConfirmStatus(receipt.status) ? receipt.status : null
    if (status) {
      const proposalId = typeof receipt?.proposal_id === 'string' && receipt.proposal_id
        ? receipt.proposal_id
        : card.proposalId
      applyConfirmResult(proposalId, status, typeof receipt?.message === 'string' ? receipt.message : '')
      scheduleRefresh(250)
      return
    }
    // 没有可识别回执：保持待确认态，等 WS；给用户明确说明而不是假装成功。
    const current = chat.confirmCard
    if (current && !current.status) {
      chat.confirmCard = { ...current, pending: false }
      chat.confirmError = '已提交，等待服务端回执；若长时间没有结果，可再次提交（服务端幂等）'
    }
    scheduleRefresh(250)
  } catch (error) {
    chat.confirmError = error instanceof Error
      ? `确认发送失败：${error.message}`
      : '确认发送失败，请稍后再试'
    const current = chat.confirmCard
    if (current && !current.status) chat.confirmCard = { ...current, pending: false }
    handleApiError(error)
  } finally {
    chat.confirmBusy = false
  }
}

// ── 斜杠命令结果 ──

export function dismissCommandNotice(id: string): void {
  chat.commandNotices = chat.commandNotices.filter((notice) => notice.id !== id)
}

// ── 版本兼容（GET /version） ──

/**
 * 连接成功后查询服务端版本：min_android_version 高于本机时阻断使用并提示升级。
 * /version 不可达或字段缺失（老服务端）→ 不阻断，保持既有状态。
 */
export async function checkServerCompatibility(
  currentVersion: string = __APP_VERSION__,
): Promise<void> {
  if (!settings.serverBase) return
  if (compatInFlight) return compatInFlight
  const base = settings.serverBase
  compatInFlight = (async () => {
    try {
      const info = parseServerVersion(await getServerVersion())
      if (base !== settings.serverBase) return
      const result = androidCompatibility(info, currentVersion)
      if (result.compatible) {
        chat.compatBlock = null
        return
      }
      chat.compatBlock = {
        requiredVersion: result.requiredVersion,
        currentVersion,
      }
      disposeStream()
    } catch {
      /* 版本面缺席/不可达：老服务端照常可用，不阻断 */
    } finally {
      compatInFlight = null
    }
  })()
  return compatInFlight
}

// ── 生命周期入口（App.vue 挂接） ──

export async function onAppActive(): Promise<void> {
  if (!settings.serverBase) return
  if (!chat.booted) return
  void loadBrand()
  void checkServerCompatibility()
  // 切回前台重新拉模型配置状态（电脑端配好后提示立即收起）
  void refreshSetupStatus()
  if (!chat.compatBlock && (!connection || chat.status === 'closed')) connectStream()
  await flushOutbox()
  await Promise.all([
    refreshTimeline(),
    chat.currentSid ? refreshHistory() : Promise.resolve(),
  ])
}

// ── 工具 ──

function scheduleRefresh(delayMs: number): void {
  setTimeout(() => {
    void refreshHistory()
    void refreshTimeline()
  }, delayMs)
}

function scheduleTimelineRefresh(delayMs: number): void {
  setTimeout(() => {
    void refreshTimeline()
  }, delayMs)
}

function scheduleRetry(delayMs: number): void {
  clearRetryTimer()
  retryTimer = setTimeout(() => {
    retryTimer = null
    void flushOutbox()
  }, delayMs)
}

function clearRetryTimer(): void {
  if (retryTimer !== null) {
    clearTimeout(retryTimer)
    retryTimer = null
  }
}

function clearFinalizeTimer(): void {
  if (finalizeTimer !== null) {
    clearTimeout(finalizeTimer)
    finalizeTimer = null
  }
}

function handleApiError(error: unknown): void {
  const apiError = error instanceof ApiError ? error : null
  // 503 model_not_configured 不是网络错误：展示同一条「缺模型」只读提示，不进通用横幅
  if (apiError && apiError.kind === 'model-config') {
    noteChatModelMissing()
    return
  }
  const message = error instanceof Error ? error.message : String(error)
  chat.banner = message
  if (apiError && (apiError.kind === 'auth' || apiError.kind === 'server-config')) {
    chat.authError = true
  }
}

/** 最近一条待发消息的会话（离线冷启动的显示锚点）。 */
function newestPendingSessionId(): string {
  for (let index = chat.outbox.length - 1; index >= 0; index -= 1) {
    const entry = chat.outbox[index]
    if (entry.state === 'pending' || entry.state === 'sending') return entry.sessionId
  }
  return ''
}

export function dismissBanner(): void {
  chat.banner = ''
}

function nowISO(): string {
  const d = new Date()
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}
