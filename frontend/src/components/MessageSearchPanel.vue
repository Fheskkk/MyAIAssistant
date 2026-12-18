<script setup lang="ts">
/**
 * MessageSearchPanel ——全局历史消息查找浮层（侧栏入口打开，任意页面可用）。
 *
 * 数据面：GET /history/search?q=&limit=（服务端覆盖全部历史，复用既有内存时间线，
 * 不新增表）。四态：空查询提示 / 搜索中 / 失败可重试 / 无结果，命中列表带
 * 角色、时间、摘要（关键词高亮）与前后文。
 *
 * 交互：点结果 → 记锚点 + 回对话页（ChatView 拉锚点页、定位并短暂高亮）；
 * Esc / 点遮罩 / 关闭按钮退出；输入 300ms 去抖自动搜，Enter 立即搜。
 */
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError, apiRequest } from '../api/client'
import { brand } from '../stores/brand'
import { closeMessageSearch, searchOpen } from '../stores/messageSearch'

interface ContextMessage {
  event_id?: string
  role?: string
  content?: string
}
interface SearchHit {
  event_id: string
  ts: string
  session_id?: string
  role?: string
  excerpt: string
  before?: ContextMessage[]
  after?: ContextMessage[]
}
interface SearchResponse {
  items?: SearchHit[]
  total?: number
}

const SEARCH_LIMIT = 30
const SEARCH_DEBOUNCE_MS = 300

const router = useRouter()
const query = ref('')
const items = ref<SearchHit[]>([])
const total = ref(0)
const loading = ref(false)
const error = ref('')
/** 至少搜过一次（区分「还没搜」与「没有结果」） */
const searched = ref(false)
const inputEl = ref<HTMLInputElement | null>(null)

let debounceTimer: ReturnType<typeof setTimeout> | null = null
/** 请求序号：迟到的旧响应不覆盖新结果 */
let requestSeq = 0
/** 打开前的焦点元素：关闭时还焦点（Esc/关闭按钮后不落回 body） */
let restoreFocusEl: HTMLElement | null = null

const keyword = computed(() => query.value.trim())
const canSearch = computed(() => keyword.value.length > 0)

function clearDebounce(): void {
  if (debounceTimer !== null) {
    clearTimeout(debounceTimer)
    debounceTimer = null
  }
}

async function runSearch(): Promise<void> {
  clearDebounce()
  const value = keyword.value
  if (!value) {
    items.value = []
    total.value = 0
    searched.value = false
    error.value = ''
    loading.value = false
    return
  }
  requestSeq += 1
  const seq = requestSeq
  loading.value = true
  error.value = ''
  try {
    const data = await apiRequest<SearchResponse>(
      'GET',
      `history/search?limit=${SEARCH_LIMIT}&q=${encodeURIComponent(value)}`,
    )
    if (seq !== requestSeq) return
    items.value = Array.isArray(data?.items) ? data.items : []
    total.value = typeof data?.total === 'number' ? data.total : items.value.length
    searched.value = true
  } catch (e) {
    if (seq !== requestSeq) return
    // 旧服务端没有该端点（404）：与 changelog 同一句文案，别让用户以为是「没找到」
    error.value =
      e instanceof ApiError && e.status === 404
        ? '服务端不支持搜索，请升级服务端'
        : e instanceof Error ? e.message : String(e)
    items.value = []
    searched.value = false
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function scheduleSearch(): void {
  clearDebounce()
  debounceTimer = setTimeout(() => {
    debounceTimer = null
    void runSearch()
  }, SEARCH_DEBOUNCE_MS)
}

watch(query, scheduleSearch)

watch(searchOpen, (open) => {
  if (!open) {
    clearDebounce()
    const target = restoreFocusEl
    restoreFocusEl = null
    // 回焦到入口按钮：Esc 关闭后键盘不落在 body（读屏与 Tab 序都从这里续）
    if (target && document.body.contains(target)) target.focus()
    return
  }
  restoreFocusEl = document.activeElement instanceof HTMLElement
    ? document.activeElement
    : null
  void nextTick(() => {
    inputEl.value?.focus()
    inputEl.value?.select()
  })
})

onUnmounted(clearDebounce)

/** 结果点击：关浮层 → 对话页带锚点参数（ChatView 拉锚点页定位并短暂高亮） */
function jumpTo(hit: SearchHit): void {
  closeMessageSearch()
  void router.push({ path: '/', query: { anchor: hit.event_id } })
}

function close(): void {
  closeMessageSearch()
}

function roleLabel(role?: string): string {
  if (role === 'user') return brand.value.user_name
  if (role === 'assistant') return brand.value.ai_name
  return '系统'
}

function formatWhen(ts: string): string {
  const date = new Date(ts)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

/** 关键词高亮分段（大小写不敏感，与后端子串匹配同口径） */
interface Segment { text: string; hit: boolean }

function segments(text: string, needle: string): Segment[] {
  const source = text ?? ''
  const target = needle.trim()
  if (!target) return [{ text: source, hit: false }]
  const lowerSource = source.toLowerCase()
  const lowerTarget = target.toLowerCase()
  const out: Segment[] = []
  let from = 0
  while (from < source.length) {
    const index = lowerSource.indexOf(lowerTarget, from)
    if (index < 0) {
      out.push({ text: source.slice(from), hit: false })
      break
    }
    if (index > from) out.push({ text: source.slice(from, index), hit: false })
    out.push({ text: source.slice(index, index + target.length), hit: true })
    from = index + target.length
  }
  return out.length ? out : [{ text: source, hit: false }]
}

function excerptSegments(hit: SearchHit): Segment[] {
  return segments(hit.excerpt ?? '', keyword.value)
}

function contextLine(message: ContextMessage): string {
  const text = (message.content ?? '').replace(/\s+/g, ' ').trim()
  return text.length > 90 ? `${text.slice(0, 90)}…` : text
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="searchOpen"
      class="search-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="查找消息"
      @click.self="close"
      @keydown.esc="close"
    >
      <div class="search-panel">
        <div class="search-head">
          <span class="search-title">查找消息</span>
          <span class="search-scope">全部历史</span>
          <button type="button" class="search-close" aria-label="关闭查找" @click="close">✕</button>
        </div>

        <div class="search-input-row">
          <input
            ref="inputEl"
            v-model="query"
            class="search-input"
            type="search"
            data-testid="message-search-input"
            placeholder="输入关键词，回车搜索"
            aria-label="搜索关键词"
            @keydown.enter.prevent="runSearch"
          />
          <button
            type="button"
            class="search-submit"
            data-testid="message-search-submit"
            :disabled="!canSearch || loading"
            @click="runSearch"
          >
            搜索
          </button>
        </div>

        <div class="search-body" data-testid="message-search-body">
          <p v-if="!canSearch" class="search-state">输入关键词，搜索全部历史消息（含 PC 与手机）</p>
          <p v-else-if="loading" class="search-state" role="status">搜索中…</p>
          <div v-else-if="error" class="search-state search-error" role="alert">
            <span>搜索失败：{{ error }}</span>
            <button type="button" class="search-retry" @click="runSearch">重试</button>
          </div>
          <p v-else-if="searched && !items.length" class="search-state" data-testid="message-search-empty">
            没有找到包含「{{ keyword }}」的消息
          </p>
          <template v-else-if="items.length">
            <p class="search-count" data-testid="message-search-count">
              <template v-if="items.length < total">
                共 {{ total }} 条，显示前 {{ items.length }} 条，请缩小关键词
              </template>
              <template v-else>共 {{ total }} 条结果</template>
            </p>
            <ul class="search-results">
              <li v-for="hit in items" :key="hit.event_id">
                <button type="button" class="search-hit" @click="jumpTo(hit)">
                  <div class="hit-meta">
                    <span class="hit-role">{{ roleLabel(hit.role) }}</span>
                    <span class="hit-time">{{ formatWhen(hit.ts) }}</span>
                  </div>
                  <p
                    v-for="(line, index) in hit.before || []"
                    :key="`b${index}`"
                    class="hit-context hit-context-before"
                  >
                    {{ contextLine(line) }}
                  </p>
                  <p class="hit-excerpt">
                    <span
                      v-for="(seg, index) in excerptSegments(hit)"
                      :key="`s${index}`"
                      :class="{ 'hit-mark': seg.hit }"
                    >{{ seg.text }}</span>
                  </p>
                  <p
                    v-for="(line, index) in hit.after || []"
                    :key="`a${index}`"
                    class="hit-context hit-context-after"
                  >
                    {{ contextLine(line) }}
                  </p>
                </button>
              </li>
            </ul>
          </template>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.search-backdrop {
  position: fixed;
  inset: 0;
  z-index: 150;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 8vh 16px 16px;
  background: color-mix(in srgb, var(--bg-0) 62%, transparent);
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
}
.search-panel {
  width: min(680px, 100%);
  max-height: 76vh;
  display: flex;
  flex-direction: column;
  border: 1px solid var(--card-border);
  border-radius: var(--radius-lg);
  background: var(--card-bg);
  box-shadow: var(--popover-shadow);
  color: var(--text-soft);
  overflow: hidden;
}
.search-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 16px 8px;
}
.search-title { font-size: 14px; font-weight: 600; color: var(--text-bright); }
.search-scope { font-size: 11px; color: var(--text-dim); }
.search-close {
  margin-left: auto;
  width: 24px;
  height: 24px;
  border: 0;
  border-radius: 6px;
  background: none;
  color: var(--text-dim);
  cursor: pointer;
}
.search-close:hover { color: var(--text-bright); }
.search-input-row {
  display: flex;
  gap: 8px;
  padding: 0 16px 10px;
  border-bottom: 1px solid var(--border-soft);
}
.search-input {
  flex: 1;
  min-width: 0;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  background: var(--bg-input, transparent);
  color: var(--text-main);
  font-size: 13px;
}
.search-input:focus-visible { outline: 2px solid var(--focus-outline); outline-offset: 1px; }
.search-submit {
  height: 32px;
  padding: 0 14px;
  border: 1px solid var(--btn-border);
  border-radius: 8px;
  background: var(--btn-bg);
  color: var(--btn-text);
  font-size: 12px;
  cursor: pointer;
}
.search-submit:disabled { opacity: 0.5; cursor: default; }
.search-body { overflow-y: auto; padding: 10px 12px 14px; }
.search-state {
  margin: 12px 4px;
  font-size: 12.5px;
  color: var(--text-dim);
  line-height: 1.7;
}
.search-error { display: flex; align-items: center; gap: 10px; color: var(--warn); }
.search-retry {
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  background: none;
  color: var(--text-soft);
  font-size: 12px;
  padding: 2px 10px;
  cursor: pointer;
}
.search-count { margin: 2px 4px 8px; font-size: 11px; color: var(--text-dim); }
.search-results { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
.search-hit {
  display: block;
  width: 100%;
  text-align: left;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: 10px;
  background: none;
  color: inherit;
  font: inherit;
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease-soft), border-color var(--dur-fast) var(--ease-soft);
}
.search-hit:hover { background: var(--nav-hover-bg); border-color: var(--nav-hover-border); }
.search-hit:focus-visible { outline: 2px solid var(--focus-outline); outline-offset: 1px; }
.hit-meta { display: flex; align-items: baseline; gap: 8px; margin-bottom: 3px; }
.hit-role { font-size: 11.5px; font-weight: 600; color: var(--text-soft); }
.hit-time { font-family: var(--font-mono); font-size: 10.5px; color: var(--text-dim); }
.hit-excerpt {
  margin: 2px 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-body);
  word-break: break-word;
}
.hit-mark {
  color: var(--accent-text, var(--accent));
  background: var(--chip-accent-bg);
  border-radius: 3px;
  padding: 0 1px;
  font-weight: 600;
}
.hit-context {
  margin: 1px 0;
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--text-dim);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.hit-context-before { opacity: 0.85; }
</style>
