<script setup lang="ts">
/**
 * ChatView ——对话页（唯一主功能页）。
 * 单窗全局时间线（滑到顶部加载更早）+ 消息流（全局快照 + 待发 + 流式草稿合并渲染）
 * + 发送/停止/确认卡 + 前台语音通话 + 跟随滚动。
 */
import { computed, nextTick, onActivated, onDeactivated, onMounted, ref, watch } from 'vue'

import { renderMarkdown } from '../core/markdown'
import {
  intentionNoticeHeading,
  intentionNoticeHorizon,
  intentionNoticeMeta,
} from '../core/intentionNotice'
import type { DisplayEntry } from '../core/merge'
import { avatars, brand } from '../stores/brand'
import { call } from '../call'
import MessageAttachments from '../components/MessageAttachments.vue'
import { isMediaFile, UNSUPPORTED_MEDIA_TEXT } from '../gallery/format'
import {
  markOnlyThisTurnTipSeen,
  ONLY_THIS_TURN_TIP,
  shouldShowOnlyThisTurnTip,
} from '../gallery/tip'
import {
  backToLatest,
  chat,
  confirmStatusLabel,
  dismissBanner,
  dismissCommandNotice,
  dismissConfirmCard,
  discardFailed,
  jumpToAnchor,
  loadOlderTimeline,
  respondConfirm,
  retryFailed,
  sendImage,
  sendMessage,
  stopCurrentRun,
  transcript,
} from '../stores/chat'
import { chatSendBlocked, setupNotice } from '../stores/setup'
import { settings } from '../stores/settings'
import { ApiError, searchHistory } from '../api/client'
import type { HistorySearchHit } from '../api/client'

const emit = defineEmits<{
  (event: 'open-settings'): void
  (event: 'open-gallery'): void
}>()

const entries = transcript
const draft = ref('')
const scroller = ref<HTMLElement | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const following = ref(true)
const loadingOlder = ref(false)
const avatarFailed = ref<Record<'user' | 'assistant', boolean>>({ assistant: false, user: false })
const FOLLOW_THRESHOLD_PX = 80
const LOAD_OLDER_THRESHOLD_PX = 60
/** 手机端已接好的斜杠命令（结果经服务端 command 帧回显）。 */
const SUPPORTED_SLASH_COMMANDS = new Set(['/ingest-status'])

const canStop = computed(() => chat.running || chat.streaming)
/** 服务端缺对话模型：只读提示已说明原因，这里禁用发送与回车。 */
const sendBlocked = chatSendBlocked
const setupBanner = setupNotice
/** 可选缺项默认折叠成一条摘要；提示内容变化时复位 */
const optionalOpen = ref(false)
watch(setupBanner, () => {
  optionalOpen.value = false
})
const callActive = computed(() => call.state.value !== 'idle')
const composerPlaceholder = computed(() => {
  if (callActive.value) return '通话中，可直接语音交流'
  if (sendBlocked.value) return '暂时无法发送'
  return '输入消息…'
})
const callStatus = computed(() => {
  switch (call.state.value) {
    case 'connecting': return '正在接通…'
    case 'listening': return '正在聆听，说完后稍等片刻'
    case 'thinking': return '正在思考…'
    case 'speaking': return '正在回答…'
    default: return ''
  }
})
const callHint = computed(() => {
  if (call.error.value) return call.error.value
  if (call.notice.value) return call.notice.value
  if (call.state.value === 'speaking') return '需要插话时，点“打断”后直接说话'
  if (call.state.value === 'listening') return '停顿约 1 秒后自动发送'
  return ''
})

async function toggleCall(): Promise<void> {
  if (callActive.value) call.stop()
  else await call.start()
}

const serverConfigured = computed(() => settings.serverBase.trim().length > 0)
const statusText = computed(() => {
  switch (chat.status) {
    case 'connecting':
      return '连接中…'
    case 'reconnecting':
      return '重连中…'
    case 'open':
      return ''
    default:
      return chat.booted && serverConfigured.value ? '离线' : ''
  }
})

const statusClass = computed(() => ({
  warn: chat.status === 'reconnecting' || chat.status === 'connecting',
  offline: chat.status === 'closed' && chat.booted && serverConfigured.value,
}))

function isAtBottom(): boolean {
  const el = scroller.value
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= FOLLOW_THRESHOLD_PX
}

function onScroll(): void {
  following.value = isAtBottom()
  const el = scroller.value
  if (!el) return
  // 页签切换保活用：离开前的位置在滚动时就记下（onDeactivated 时 DOM 已搬走，读不到）
  lastScrollTop = el.scrollTop
  if (el.scrollTop > LOAD_OLDER_THRESHOLD_PX) return
  // 内容未溢出时不自动触发（避免一进页就连续翻旧页）
  if (el.scrollHeight <= el.clientHeight + LOAD_OLDER_THRESHOLD_PX) return
  void loadOlder()
}

async function loadOlder(): Promise<void> {
  if (loadingOlder.value || !chat.timelineHasMore) return
  const el = scroller.value
  const prevHeight = el?.scrollHeight ?? 0
  const prevTop = el?.scrollTop ?? 0
  loadingOlder.value = true
  try {
    const added = await loadOlderTimeline()
    if (!added) return
    // 滚动锚定：prepend 后视口保持在原位置，不跳到顶部
    await nextTick()
    const target = scroller.value
    if (target) target.scrollTop = prevTop + (target.scrollHeight - prevHeight)
  } finally {
    loadingOlder.value = false
  }
}

async function scrollToBottom(): Promise<void> {
  await nextTick()
  const el = scroller.value
  if (el) el.scrollTop = el.scrollHeight
}

// ── 页签保活：KeepAlive 复用组件时滚动容器重新插入会把 scrollTop 归零 ──
/** 离开时的滚动位置（onScroll 持续更新；0 = 从未滚动/新会话） */
let lastScrollTop = 0

onDeactivated(() => {
  // 不在这里读 scrollTop：KeepAlive 先 move() 到隐藏容器、再触发 deactivated，
  // 此时节点已脱离文档（isConnected=false），浏览器把 scrollTop 归 0——读了会把
  // onScroll 记录的正确位置覆盖成 0，切回来就回顶。位置一律以 onScroll 记录为准。
  const el = scroller.value
  if (el && el.isConnected) lastScrollTop = el.scrollTop
})

onActivated(() => {
  const el = scroller.value
  if (!el) return
  // 跳转看旧消息的窗：位置与「回到最新」都要保住，不能被跟随态拉到底
  if (following.value && !chat.jumpedAway) {
    // 跟随态：本来就该贴底（含流式中）
    void scrollToBottom()
    return
  }
  // 暂停态：恢复到离开前的位置（下一页渲染完再写一次，避免被布局抖动覆盖）
  el.scrollTop = lastScrollTop
  void nextTick(() => {
    if (scroller.value && !following.value) scroller.value.scrollTop = lastScrollTop
  })
})

watch(
  () => [entries.value.length, chat.streamingText, chat.confirmCard] as const,
  () => {
    if (following.value) void scrollToBottom()
  },
)

async function onSend(): Promise<void> {
  const text = draft.value.trim()
  if (!text) return
  // 缺对话模型：保留草稿，不发也不清空（原因见顶部只读提示）
  if (sendBlocked.value) return
  // 斜杠命令：手机端只接已支持的那几个；其余明确提示，避免“发了没反应”
  const command = text.split(/\s+/)[0]
  if (command.startsWith('/') && !SUPPORTED_SLASH_COMMANDS.has(command.toLowerCase())) {
    chat.banner = `手机端暂不支持命令 ${command}；请直接用文字告诉 TA 你想做什么`
    return
  }
  draft.value = ''
  following.value = true
  await sendMessage(text)
  await scrollToBottom()
}

function pickImage(): void {
  fileInput.value?.click()
}

async function onImagePicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  // 音视频不静默失败：与服务端 415 同一句文案
  if (isMediaFile(file)) {
    chat.banner = UNSUPPORTED_MEDIA_TEXT
    return
  }
  // 首次发图讲清「仅本轮」与图库的差别（每台设备只提示一次）
  if (await shouldShowOnlyThisTurnTip()) {
    chat.banner = ONLY_THIS_TURN_TIP
    void markOnlyThisTurnTipSeen()
  }
  following.value = true
  await sendImage(file)
  await scrollToBottom()
}

function avatarFor(role: 'user' | 'assistant' | 'system'): string {
  const url = role === 'user' ? avatars.user : avatars.ai
  return avatarFailed.value[role === 'user' ? 'user' : 'assistant'] ? '' : url
}

function avatarLabel(role: 'user' | 'assistant' | 'system'): string {
  return role === 'user' ? brand.user_name : brand.ai_name
}

watch(
  () => [avatars.ai, avatars.user],
  () => {
    avatarFailed.value = { assistant: false, user: false }
  },
)

function onAvatarError(role: 'user' | 'assistant' | 'system'): void {
  avatarFailed.value[role === 'user' ? 'user' : 'assistant'] = true
}

function openSettings(): void {
  emit('open-settings')
}

// ── 消息查找（覆盖全部历史；点结果跳到对应消息并短暂高亮）──

const searchOpen = ref(false)
const searchQuery = ref('')
const searchItems = ref<HistorySearchHit[]>([])
const searchTotal = ref(0)
const searchLoading = ref(false)
const searchError = ref('')
const searched = ref(false)
const searchInputEl = ref<HTMLInputElement | null>(null)
/** 高亮中的消息 key（约 2s 后自动去掉） */
const highlightKey = ref('')
let highlightTimer: ReturnType<typeof setTimeout> | null = null
const HIGHLIGHT_MS = 2200

const searchKeyword = computed(() => searchQuery.value.trim())
const canSearch = computed(() => searchKeyword.value.length > 0)

function openSearch(): void {
  searchOpen.value = true
  searchError.value = ''
  void nextTick(() => searchInputEl.value?.focus())
}

function closeSearch(): void {
  searchOpen.value = false
}

async function runSearch(): Promise<void> {
  const value = searchKeyword.value
  if (!value) {
    searchItems.value = []
    searchTotal.value = 0
    searched.value = false
    return
  }
  searchLoading.value = true
  searchError.value = ''
  try {
    const result = await searchHistory(value)
    searchItems.value = result.items
    searchTotal.value = result.total
    searched.value = true
  } catch (e) {
    // 404 = 旧服务端没有这个端点：与 changelog 同一句文案，不冒充「没找到」
    searchError.value =
      e instanceof ApiError && e.status === 404
        ? '服务端不支持搜索，请升级服务端'
        : e instanceof Error ? e.message : String(e)
    searchItems.value = []
    searched.value = false
  } finally {
    searchLoading.value = false
  }
}

/** 点结果：拉锚点页替换时间线 → 关浮层 → 滚到目标并短暂高亮 */
async function openSearchHit(hit: HistorySearchHit): Promise<void> {
  // 先解除跟随：否则 entries 长度变化会把视图又拉回底部，落不到目标消息
  following.value = false
  const ok = await jumpToAnchor(hit.event_id)
  if (!ok) {
    // 失败不关浮层：错误留在原位（浮层里），用户可以直接改词重搜
    searchError.value = '无法定位这条消息，可能已被删除；请换个关键词重试'
    return
  }
  closeSearch()
  await nextTick()
  // 展示层的 key = `evt:<event_id>`（merge.ts 口径），用它定位与高亮
  const key = `evt:${hit.event_id}`
  const target = transcript.value.find((entry) => entry.key === key)
  if (!target) return
  const node = scroller.value?.querySelector<HTMLElement>(`[data-key="${key}"]`)
  if (node && typeof node.scrollIntoView === 'function') node.scrollIntoView({ block: 'center' })
  highlightKey.value = key
  if (highlightTimer !== null) clearTimeout(highlightTimer)
  highlightTimer = setTimeout(() => {
    highlightKey.value = ''
    highlightTimer = null
  }, HIGHLIGHT_MS)
}

/** 回到最新：重拉最新一页并回底 */
async function returnToLatest(): Promise<void> {
  highlightKey.value = ''
  await backToLatest()
  await scrollToBottom()
}

/** 时间只给 HH:MM（完整日期放 title/aria-label） */
function formatClock(ts: string): string {
  if (!ts) return ''
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return ''
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}`
}

function formatFullDate(ts: string): string {
  if (!ts) return ''
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return ''
  const p = (n: number): string => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

/** 复制反馈中的 key（1.2s 还原） */
const copiedKey = ref('')
let copyTimer: ReturnType<typeof setTimeout> | null = null

async function copyEntry(entry: DisplayEntry): Promise<void> {
  const text = entry.content || ''
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // WebView 里 clipboard 可能缺席/被拒：textarea + execCommand 兜底
    const ta = document.createElement('textarea')
    ta.value = text
    document.body.appendChild(ta)
    ta.select()
    document.execCommand('copy')
    document.body.removeChild(ta)
  }
  copiedKey.value = entry.key
  if (copyTimer !== null) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => {
    copiedKey.value = ''
    copyTimer = null
  }, 1200)
}

/** 关键词高亮分段（与后端子串匹配同口径，大小写不敏感） */
function highlightSegments(text: string): Array<{ text: string; hit: boolean }> {
  const source = text ?? ''
  const needle = searchKeyword.value
  if (!needle) return [{ text: source, hit: false }]
  const lowerSource = source.toLowerCase()
  const lowerNeedle = needle.toLowerCase()
  const out: Array<{ text: string; hit: boolean }> = []
  let from = 0
  while (from < source.length) {
    const index = lowerSource.indexOf(lowerNeedle, from)
    if (index < 0) {
      out.push({ text: source.slice(from), hit: false })
      break
    }
    if (index > from) out.push({ text: source.slice(from, index), hit: false })
    out.push({ text: source.slice(index, index + needle.length), hit: true })
    from = index + needle.length
  }
  return out.length ? out : [{ text: source, hit: false }]
}

onMounted(() => {
  void scrollToBottom()
})
</script>

<template>
  <div class="chat-shell">
    <header class="chat-header">
      <span class="icon-spacer" aria-hidden="true"></span>
      <div class="chat-title">
        <span class="title-text">MyAIAssistant</span>
        <span v-if="statusText" class="status" :class="statusClass">{{ statusText }}</span>
      </div>
      <button
        class="icon-btn"
        type="button"
        aria-label="查找历史消息"
        data-testid="chat-search-entry"
        @click="openSearch"
      >
        <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
          <path
            d="M10.5 17a6.5 6.5 0 1 0 0-13 6.5 6.5 0 0 0 0 13Zm4.7-1.8L20 20"
            fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"
          />
        </svg>
      </button>
      <button
        class="icon-btn"
        type="button"
        aria-label="打开图库"
        data-testid="chat-gallery-entry"
        @click="emit('open-gallery')"
      >
        <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
          <path
            d="M4 6.5A2.5 2.5 0 0 1 6.5 4h11A2.5 2.5 0 0 1 20 6.5v11a2.5 2.5 0 0 1-2.5 2.5h-11A2.5 2.5 0 0 1 4 17.5v-11Zm2.5-.5a.5.5 0 0 0-.5.5v8.2l3.6-3.6 2.9 2.9 3.1-3.1 2.4 2.4V6.5a.5.5 0 0 0-.5-.5h-11Zm3 3.2a1.6 1.6 0 1 1 0-3.2 1.6 1.6 0 0 1 0 3.2Z"
            fill="currentColor"
          />
        </svg>
      </button>
    </header>

    <!-- 模型未配置：只读提示（安卓没有模型配置入口，指路电脑端；不放设置跳转） -->
    <section
      v-if="setupBanner"
      id="setup-banner"
      class="setup-banner"
      :class="setupBanner.tone"
      :role="setupBanner.tone === 'block' ? 'alert' : 'status'"
      :aria-live="setupBanner.tone === 'muted' ? 'off' : 'polite'"
      data-testid="setup-banner"
    >
      <div class="setup-head">
        <span class="setup-dot" aria-hidden="true"></span>
        <strong class="setup-title">{{ setupBanner.title }}</strong>
      </div>
      <p v-for="line in setupBanner.lines" :key="line" class="setup-line">{{ line }}</p>
      <template v-if="setupBanner.optionalLabels.length">
        <button
          type="button"
          class="setup-optional-toggle"
          :aria-expanded="optionalOpen"
          data-testid="setup-optional-toggle"
          @click="optionalOpen = !optionalOpen"
        >
          <span class="setup-optional-text">{{ setupBanner.optionalSummary }}</span>
          <span class="setup-optional-action">{{ optionalOpen ? '收起' : '展开' }}</span>
        </button>
        <ul v-if="optionalOpen" class="setup-optional" data-testid="setup-optional">
          <li v-for="label in setupBanner.optionalLabels" :key="label">
            {{ label }}未配置（可选，不影响使用）
          </li>
        </ul>
      </template>
    </section>

    <div v-if="chat.compatBlock" class="compat-block" role="alertdialog" aria-label="需要升级客户端">
      <div class="compat-card">
        <h2>需要升级客户端</h2>
        <p>
          服务器要求安卓客户端至少 v{{ chat.compatBlock.requiredVersion }}，
          当前版本 v{{ chat.compatBlock.currentVersion }}。
        </p>
        <p class="hint">请到设置页检查更新；也可以先切换到版本兼容的服务器。</p>
        <button class="primary-btn" @click="openSettings">去设置</button>
      </div>
    </div>

    <button v-if="chat.banner" class="banner" @click="dismissBanner">
      {{ chat.banner }}（点按关闭）
    </button>
    <button v-if="chat.authError" class="banner auth" @click="openSettings">
      连接认证失败——点按前往设置更新访问令牌
    </button>

    <main ref="scroller" class="messages" @scroll="onScroll">
      <div v-if="loadingOlder" class="older-hint">加载更早消息…</div>
      <div v-if="chat.imageUploading" class="older-hint">图片上传中…</div>

      <div v-if="!entries.length" class="empty-hint">
        <div class="empty-icon">✳</div>
        <p>和 TA 说点什么吧</p>
        <p class="empty-sub">消息经服务器落盘，PC 与手机会保持一致</p>
      </div>

      <template v-for="entry in entries" :key="entry.key">
        <!-- 安排变更通知卡片（历史条目）：在消息流中按时间顺序显示，无关闭按钮 -->
        <div
          v-if="entry.intentionNotice"
          class="intention-notice-card"
          :class="`is-${entry.intentionNotice.action}`"
          :data-key="entry.key"
          data-testid="intention-notice-card"
          :data-notice-action="entry.intentionNotice.action"
        >
          <div class="intention-notice-head">
            <span class="intention-notice-icon">{{ entry.intentionNotice.action === 'created' ? '+' : '−' }}</span>
            <strong class="intention-notice-title">{{ intentionNoticeHeading(entry.intentionNotice.action) }}</strong>
            <span class="intention-notice-badge">{{ intentionNoticeHorizon(entry.intentionNotice.horizon) }}</span>
          </div>
          <div class="intention-notice-name">{{ entry.intentionNotice.title || '（未命名安排）' }}</div>
          <div
            v-if="intentionNoticeMeta(entry.intentionNotice)"
            class="intention-notice-meta"
          >{{ intentionNoticeMeta(entry.intentionNotice) }}</div>
        </div>

        <div
          v-else
          class="msg"
          :class="[entry.role, { flash: highlightKey && entry.key === highlightKey }]"
          :data-key="entry.key"
        >
          <div class="message-row">
            <div class="msg-avatar" :class="entry.role" aria-hidden="true">
              <img
                v-if="avatarFor(entry.role)"
                :src="avatarFor(entry.role)"
                alt=""
                @error="onAvatarError(entry.role)"
              />
              <span v-else class="avatar-fallback">{{ avatarLabel(entry.role).slice(0, 1) }}</span>
            </div>
            <div class="message-body">
              <div
                class="bubble"
                :class="{ failed: entry.outboxState === 'failed', streaming: entry.streaming }"
              >
                <span class="bubble-text" v-html="renderMarkdown(entry.content)"></span>
                <span v-if="entry.streaming" class="cursor">▍</span>
                <MessageAttachments
                  v-if="entry.assets?.length"
                  :assets="entry.assets"
                  :kind="entry.assetKind"
                />
              </div>
              <!-- 固定操作行：高度常驻，图标默认低对比度；不推动布局、不被底部页签遮挡 -->
              <div class="meta message-actions" data-testid="message-actions">
                <span v-if="entry.outboxState === 'pending'" class="msg-state">发送中…</span>
                <template v-else-if="entry.outboxState === 'failed'">
                  <button
                    type="button"
                    class="msg-action primary"
                    data-testid="message-retry"
                    @click="entry.clientMessageId && retryFailed(entry.clientMessageId)"
                  >重试</button>
                  <button
                    type="button"
                    class="msg-action"
                    data-testid="message-discard"
                    @click="entry.clientMessageId && discardFailed(entry.clientMessageId)"
                  >移除</button>
                </template>
                <button
                  v-if="entry.content"
                  type="button"
                  class="msg-action"
                  :class="{ copied: copiedKey === entry.key }"
                  data-testid="message-copy"
                  :aria-label="copiedKey === entry.key ? '已复制' : '复制消息'"
                  title="复制"
                  @click="copyEntry(entry)"
                >
                  <svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true">
                    <path
                      d="M9 8V6.5A2.5 2.5 0 0 1 11.5 4h6A2.5 2.5 0 0 1 20 6.5v6a2.5 2.5 0 0 1-2.5 2.5H16M6.5 9h6A2.5 2.5 0 0 1 15 11.5v6A2.5 2.5 0 0 1 12.5 20h-6A2.5 2.5 0 0 1 4 17.5v-6A2.5 2.5 0 0 1 6.5 9Z"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.7"
                      stroke-linejoin="round"
                    />
                  </svg>
                  <span v-if="copiedKey === entry.key" class="msg-action-text">已复制</span>
                </button>
                <span v-if="entry.incomplete" class="incomplete-badge">未完成</span>
                <span
                  class="meta-time"
                  :title="formatFullDate(entry.ts)"
                  :aria-label="`发送时间 ${formatFullDate(entry.ts)}`"
                >{{ formatClock(entry.ts) }}</span>
              </div>
            </div>
          </div>
        </div>
      </template>

      <div v-for="notice in chat.commandNotices" :key="notice.id" class="command-card">
        <div class="command-head">
          <strong>{{ notice.name ? `/${notice.name}` : '命令结果' }}</strong>
          <button class="command-close" aria-label="关闭命令结果" @click="dismissCommandNotice(notice.id)">✕</button>
        </div>
        <div class="command-text">{{ notice.summary || '命令已受理' }}</div>
      </div>

      <div v-if="chat.confirmCard" class="confirm-card" :data-status="chat.confirmCard.status || 'pending'">
        <div class="confirm-q">{{ chat.confirmCard.question || '需要你确认的高危操作' }}</div>

        <template v-if="chat.confirmCard.status">
          <div class="confirm-settled">
            <span class="confirm-status" :class="`is-${chat.confirmCard.status}`">
              {{ confirmStatusLabel(chat.confirmCard.status) }}
            </span>
            <button class="confirm-close" type="button" @click="dismissConfirmCard">关闭</button>
          </div>
          <p class="confirm-result" role="status">{{ chat.confirmCard.message }}</p>
        </template>

        <template v-else>
          <div class="confirm-options">
            <button
              class="opt-btn reject"
              type="button"
              :disabled="chat.confirmBusy"
              @click="respondConfirm(false)"
            >
              {{ chat.confirmBusy ? '处理中…' : '拒绝' }}
            </button>
            <button
              class="opt-btn accept"
              type="button"
              :disabled="chat.confirmBusy"
              @click="respondConfirm(true)"
            >
              {{ chat.confirmBusy ? '处理中…' : '确认' }}
            </button>
          </div>
          <p v-if="chat.confirmCard.pending" class="confirm-pending" role="status">已提交，等待服务端回执…</p>
        </template>

        <p v-if="chat.confirmError" class="confirm-error">{{ chat.confirmError }}</p>
      </div>
    </main>

    <section v-if="callActive" class="call-panel" aria-label="语音通话">
      <div class="call-orb" :class="call.state.value" aria-hidden="true"></div>
      <div class="call-copy">
        <strong>{{ callStatus }}</strong>
        <span v-if="call.userText.value" class="call-user-text">{{ call.userText.value }}</span>
        <span v-else-if="call.assistantText.value" class="call-assistant-text">{{ call.assistantText.value }}</span>
        <span v-else-if="callHint" class="call-hint">{{ callHint }}</span>
      </div>
      <div class="call-actions">
        <button
          v-if="call.state.value === 'speaking' || call.state.value === 'thinking'"
          class="call-interrupt"
          type="button"
          @click="call.interrupt()"
        >打断</button>
        <button class="call-hangup" type="button" aria-label="挂断通话" @click="call.stop()">挂断</button>
      </div>
    </section>

    <button
      v-if="chat.hasNewer || chat.jumpedAway"
      class="return-latest"
      type="button"
      data-testid="chat-return-latest"
      @click="returnToLatest"
    >回到最新</button>

    <footer class="composer">
      <button
        class="attach-btn"
        type="button"
        aria-label="发送图片"
        :disabled="callActive || chat.imageUploading"
        @click="pickImage"
      >
        <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
          <path d="M4 6.5A2.5 2.5 0 0 1 6.5 4h11A2.5 2.5 0 0 1 20 6.5v11a2.5 2.5 0 0 1-2.5 2.5h-11A2.5 2.5 0 0 1 4 17.5v-11Zm2.5-.5a.5.5 0 0 0-.5.5v8.2l3.6-3.6 2.9 2.9 3.1-3.1 2.4 2.4V6.5a.5.5 0 0 0-.5-.5h-11Zm3 3.2a1.6 1.6 0 1 1 0-3.2 1.6 1.6 0 0 1 0 3.2Z" fill="currentColor" />
        </svg>
      </button>
      <input ref="fileInput" type="file" accept="image/*" hidden @change="onImagePicked" />
      <button
        class="call-toggle"
        :class="{ active: callActive }"
        type="button"
        :aria-label="callActive ? '结束通话' : '开始语音通话'"
        @click="toggleCall"
      >
        <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
          <path d="M7.2 3.5 4.4 5.1c-.8.5-1.2 1.4-1 2.3.8 4.2 3.1 8 6.5 10.5 2.4 1.8 5.2 2.8 7.8 2.6.9-.1 1.7-.7 2-1.6l.8-2.4-4.2-1.9-1.5 1.8c-2.5-1.2-4.5-3.2-5.7-5.7l1.8-1.5-1.7-4.2Z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" />
        </svg>
      </button>
      <button v-if="canStop && !callActive" class="stop-btn" @click="stopCurrentRun">停止</button>
      <textarea
        v-model="draft"
        class="input"
        rows="1"
        :disabled="callActive"
        :placeholder="composerPlaceholder"
        enterkeyhint="send"
        @keydown.enter.exact.prevent="onSend"
      ></textarea>
      <button
        class="send-btn"
        :disabled="!draft.trim() || callActive || sendBlocked"
        :aria-describedby="sendBlocked ? 'setup-banner' : undefined"
        @click="onSend"
      >发送</button>
    </footer>

    <!-- 消息查找浮层（覆盖全部历史；点结果跳到对应消息并短暂高亮） -->
    <section
      v-if="searchOpen"
      class="search-overlay"
      role="dialog"
      aria-modal="true"
      aria-label="查找消息"
    >
      <header class="search-head">
        <input
          ref="searchInputEl"
          v-model="searchQuery"
          class="search-input"
          type="search"
          data-testid="mobile-search-input"
          placeholder="输入关键词"
          aria-label="搜索关键词"
          @keydown.enter.prevent="runSearch"
        />
        <button class="search-cancel" type="button" @click="closeSearch">取消</button>
      </header>
      <div class="search-body" data-testid="mobile-search-body">
        <p v-if="!canSearch" class="search-hint">输入关键词，搜索全部历史消息</p>
        <p v-else-if="searchLoading" class="search-hint" role="status">搜索中…</p>
        <div v-else-if="searchError" class="search-hint" role="alert">
          <span>搜索失败：{{ searchError }}</span>
          <button class="search-retry" type="button" @click="runSearch">重试</button>
        </div>
        <p v-else-if="searched && !searchItems.length" class="search-hint" data-testid="mobile-search-empty">
          没有找到包含「{{ searchKeyword }}」的消息
        </p>
        <template v-else-if="searchItems.length">
          <p class="search-count">
            <template v-if="searchItems.length < searchTotal">
              共 {{ searchTotal }} 条，显示前 {{ searchItems.length }} 条，请缩小关键词
            </template>
            <template v-else>共 {{ searchTotal }} 条结果</template>
          </p>
          <button
            v-for="hit in searchItems"
            :key="hit.event_id"
            class="search-hit"
            type="button"
            @click="openSearchHit(hit)"
          >
            <span class="hit-meta">
              {{ hit.role === 'user' ? brand.user_name : brand.ai_name }} · {{ formatFullDate(hit.ts) }}
            </span>
            <span
              v-for="(line, index) in hit.before || []"
              :key="`b${index}`"
              class="hit-context"
            >{{ line.content }}</span>
            <span class="hit-excerpt">
              <template v-for="(seg, index) in highlightSegments(hit.excerpt)" :key="`s${index}`">
                <mark v-if="seg.hit">{{ seg.text }}</mark>
                <template v-else>{{ seg.text }}</template>
              </template>
            </span>
            <span
              v-for="(line, index) in hit.after || []"
              :key="`a${index}`"
              class="hit-context"
            >{{ line.content }}</span>
          </button>
        </template>
      </div>
    </section>
  </div>
</template>
