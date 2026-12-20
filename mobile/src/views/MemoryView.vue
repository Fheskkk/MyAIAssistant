<script setup lang="ts">
/**
 * 安卓记忆页（覆盖层，从「我的 → 记忆与知识」进入）。
 *
 * 与电脑端第三批同口径：数字卡 + 资料列表 + 日记/图库入口。
 * - GET /recall/status → 对话原文索引（条数 / 切块 / 向量）；
 * - GET /knowledge/libraries?include=index → 逐库索引计数；
 * - GET /knowledge/files → 知识资料列表（服务端已排除日记与图库），键集游标分页。
 *
 * 分页口径（docs/design/knowledge-api.md §2.1.1）：
 * - 列表按 next_cursor 逐页累积，末页（next_cursor=null）停止；筛选交给服务端
 *   （library_id），不对已加载页本地过滤/统计；
 * - 「共 N 条」读 total、「失败 N 件」读 status=failed 的 total、「存储占用」用
 *   ?limit=1 读 total_bytes，三者都是过滤后全库口径，不遍历已加载条目累加；
 * - 刷新或筛选变化一律回到第一页重新取，避免累积页里残留已删除条目。
 *
 * 任一来源失败或字段缺席 = 对应数字显示「状态不可用」，不用 0 冒充。
 * 手机端只读：建库、改设置、按库重建仍在电脑端；日记编辑也未在手机端提供。
 */
import { computed, onMounted, ref } from 'vue'

import { apiRequest } from '../api/client'
import {
  KNOWLEDGE_PAGE_SIZE,
  listKnowledgeFiles,
  type KnowledgeDocumentRow,
} from '../api/knowledge'

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'open-gallery'): void
}>()

type SourceState = 'loading' | 'ready' | 'unavailable'

interface ConversationIndexStatus {
  messages?: number
  chunks?: number
  vectors?: number
  pending_messages?: boolean
}

interface LibraryIndexStatus {
  documents?: number
  failed_documents?: number
  chunks?: number
  vectors?: number
  missing_vectors?: number
}

interface LibraryRow {
  library_id: string
  name: string
  index?: LibraryIndexStatus
}

const EXCLUDED_LIBRARIES = ['diary', 'gallery']
const UNAVAILABLE = '状态不可用'

const sources = ref<Record<'recall' | 'libraries' | 'files', SourceState>>({
  recall: 'loading',
  libraries: 'loading',
  files: 'loading',
})
const conversationIndex = ref<ConversationIndexStatus | null>(null)
const libraries = ref<LibraryRow[]>([])
const documents = ref<KnowledgeDocumentRow[]>([])
const libraryFilter = ref('')
const filesTotal = ref<number | null>(null)
const knowledgeBytes = ref<number | null>(null)
const failedCount = ref<number | null>(null)
const nextCursor = ref<string | null>(null)
const loadingMore = ref(false)
const loadMoreFailed = ref(false)
const refreshing = ref(false)
const loadedOnce = ref(false)

/** 列表请求代次：筛选变化/刷新会让旧请求的结果作废（防止乱序覆盖）。 */
let filesRequestId = 0

function numeric(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function formatNumber(value: number | null): string {
  return value === null ? UNAVAILABLE : value.toLocaleString('zh-CN')
}

function formatBytes(value: number | null): string {
  if (value === null) return UNAVAILABLE
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function formatDate(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '—'
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}

function statusLabel(status: string | undefined): string {
  if (status === 'ready') return '已就绪'
  if (status === 'failed') return '处理失败'
  if (status === 'deleted') return '已删除'
  return status || '未知'
}

function statusClass(status: string | undefined): string {
  if (status === 'ready') return 'ok'
  if (status === 'failed') return 'bad'
  return 'muted'
}

async function loadRecall(): Promise<void> {
  try {
    const body = await apiRequest<{ conversation_index?: ConversationIndexStatus }>(
      'GET', 'recall/status')
    const index = body?.conversation_index
    conversationIndex.value = index && typeof index === 'object' ? index : null
    sources.value.recall = conversationIndex.value ? 'ready' : 'unavailable'
  } catch {
    conversationIndex.value = null
    sources.value.recall = 'unavailable'
  }
}

async function loadLibraries(): Promise<void> {
  try {
    const body = await apiRequest<{ libraries?: LibraryRow[] }>(
      'GET', 'knowledge/libraries?include=index')
    libraries.value = Array.isArray(body?.libraries) ? body.libraries : []
    sources.value.libraries = 'ready'
  } catch {
    libraries.value = []
    sources.value.libraries = 'unavailable'
  }
}

/** 当前库筛选的查询参数（空串 = 全部）。 */
function filterQuery(): { library_id?: string } {
  return libraryFilter.value ? { library_id: libraryFilter.value } : {}
}

/**
 * 取第一页（清除已累积页）。返回时只有仍是最新代次的请求能落状态，
 * 避免快速切库时旧响应覆盖新结果。
 */
async function loadFirstFilesPage(requestId: number): Promise<void> {
  try {
    const page = await listKnowledgeFiles({ ...filterQuery(), limit: KNOWLEDGE_PAGE_SIZE })
    if (requestId !== filesRequestId) return
    documents.value = page.documents
    filesTotal.value = page.total
    nextCursor.value = page.next_cursor
    loadMoreFailed.value = false
    sources.value.files = 'ready'
  } catch {
    if (requestId !== filesRequestId) return
    documents.value = []
    filesTotal.value = null
    nextCursor.value = null
    sources.value.files = 'unavailable'
  }
}

/**
 * 占用与失败件数：都读服务端过滤后的全量聚合值，不遍历已加载条目。
 * - 占用 = 全库知识资料原件（不含日记与图库），只要数字 → limit=1；
 * - 失败件数跟随当前库筛选 → status=failed 的 total。
 */
async function loadFilesSummary(requestId: number): Promise<void> {
  try {
    const page = await listKnowledgeFiles({ limit: 1 })
    if (requestId !== filesRequestId) return
    knowledgeBytes.value = page.total_bytes
  } catch {
    if (requestId !== filesRequestId) return
    knowledgeBytes.value = null
  }
  try {
    const page = await listKnowledgeFiles({
      ...filterQuery(),
      status: 'failed',
      limit: 1,
    })
    if (requestId !== filesRequestId) return
    failedCount.value = page.total
  } catch {
    if (requestId !== filesRequestId) return
    failedCount.value = null
  }
}

/** 回到第一页重新取（首次加载、刷新、筛选变化、新增/删除后的统一入口）。 */
async function resetFiles(): Promise<void> {
  const requestId = ++filesRequestId
  sources.value.files = 'loading'
  documents.value = []
  filesTotal.value = null
  knowledgeBytes.value = null
  failedCount.value = null
  nextCursor.value = null
  loadingMore.value = false
  loadMoreFailed.value = false
  await Promise.all([loadFirstFilesPage(requestId), loadFilesSummary(requestId)])
}

async function refresh(): Promise<void> {
  if (refreshing.value) return
  refreshing.value = true
  sources.value = { recall: 'loading', libraries: 'loading', files: 'loading' }
  await Promise.all([loadRecall(), loadLibraries(), resetFiles()])
  refreshing.value = false
  loadedOnce.value = true
}

const initialLoading = computed(() => refreshing.value && !loadedOnce.value)

const failedSources = computed(() => {
  const names: string[] = []
  if (sources.value.recall === 'unavailable') names.push('对话原文索引')
  if (sources.value.libraries === 'unavailable') names.push('知识库统计')
  if (sources.value.files === 'unavailable') names.push('知识资料列表')
  return names
})
const allFailed = computed(() => failedSources.value.length === 3)
const partialFailed = computed(() =>
  failedSources.value.length > 0 && failedSources.value.length < 3)

const conversationMessages = computed(() =>
  sources.value.recall === 'ready' ? numeric(conversationIndex.value?.messages) : null)
const conversationChunks = computed(() =>
  sources.value.recall === 'ready' ? numeric(conversationIndex.value?.chunks) : null)
const conversationVectors = computed(() =>
  sources.value.recall === 'ready' ? numeric(conversationIndex.value?.vectors) : null)
const conversationPending = computed(() => Boolean(conversationIndex.value?.pending_messages))

/** 可筛选/可统计的库（排除日记与图库）。 */
const tableLibraries = computed(() =>
  libraries.value.filter((lib) => !EXCLUDED_LIBRARIES.includes(String(lib.library_id))))

const libraryNames = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  for (const lib of tableLibraries.value) map[lib.library_id] = lib.name
  return map
})

const aggregate = computed<{
  documents: number
  failed: number
  chunks: number
  vectors: number
  missing: number
} | null>(() => {
  if (sources.value.libraries !== 'ready') return null
  const total = { documents: 0, failed: 0, chunks: 0, vectors: 0, missing: 0 }
  let seen = false
  for (const lib of tableLibraries.value) {
    const index = lib.index
    if (!index) continue
    const docs = numeric(index.documents)
    if (docs === null) continue
    seen = true
    total.documents += docs
    total.failed += numeric(index.failed_documents) ?? 0
    total.chunks += numeric(index.chunks) ?? 0
    total.vectors += numeric(index.vectors) ?? 0
    total.missing += numeric(index.missing_vectors) ?? 0
  }
  return seen ? total : null
})

/** 还有下一页：服务端 next_cursor 非 null（末页停止，不再发请求）。 */
const hasMore = computed(() => nextCursor.value !== null)

function setLibraryFilter(libraryId: string): void {
  if (libraryFilter.value === libraryId) return
  libraryFilter.value = libraryId
  void resetFiles()
}

/** 取下一页并追加；游标不前进或返回空页时按末页停止，避免死循环。 */
async function showMore(): Promise<void> {
  const cursor = nextCursor.value
  if (!cursor || loadingMore.value) return
  const requestId = filesRequestId
  loadingMore.value = true
  loadMoreFailed.value = false
  try {
    const page = await listKnowledgeFiles({
      ...filterQuery(),
      limit: KNOWLEDGE_PAGE_SIZE,
      cursor,
    })
    if (requestId !== filesRequestId) return
    const seen = new Set(documents.value.map((doc) => doc.doc_id))
    documents.value = [
      ...documents.value,
      ...page.documents.filter((doc) => !seen.has(doc.doc_id)),
    ]
    filesTotal.value = page.total
    nextCursor.value = page.next_cursor && page.next_cursor !== cursor
      ? page.next_cursor
      : null
  } catch {
    if (requestId === filesRequestId) loadMoreFailed.value = true
  } finally {
    if (requestId === filesRequestId) loadingMore.value = false
  }
}

function openGallery(): void {
  emit('open-gallery')
}

onMounted(() => {
  void refresh()
})
</script>

<template>
  <div class="memory-shell" role="dialog" aria-label="记忆与知识" data-testid="memory-page">
    <header class="memory-header">
      <button class="icon-btn" type="button" aria-label="返回" @click="emit('close')">←</button>
      <span class="memory-title">记忆与知识</span>
      <button
        class="memory-refresh"
        type="button"
        data-testid="memory-refresh"
        :disabled="refreshing"
        @click="refresh"
      >{{ refreshing ? '刷新中…' : '刷新' }}</button>
    </header>

    <main class="memory-body">
      <p class="memory-desc">
        对话原文与知识资料的真实状态；数字来自服务器，接口不可用时显示「状态不可用」。
      </p>

      <div v-if="initialLoading" class="memory-loading" data-testid="memory-loading">
        正在读取记忆状态…
      </div>
      <section v-else class="memory-stats" aria-label="记忆概览">
        <article class="memory-stat" data-testid="memory-stat-messages">
          <span class="stat-label">对话原文</span>
          <span
            v-if="conversationMessages === null"
            class="stat-unavailable"
            data-testid="memory-conversation-unavailable"
          >{{ UNAVAILABLE }}</span>
          <span v-else class="stat-value">
            {{ formatNumber(conversationMessages) }}<small>条</small>
          </span>
          <span class="stat-sub">
            <template v-if="conversationMessages !== null">
              切块 {{ formatNumber(conversationChunks) }} 段 · 向量
              {{ formatNumber(conversationVectors) }} 个
            </template>
            <template v-else>GET /recall/status 未返回 conversation_index</template>
          </span>
          <span v-if="conversationPending" class="stat-flag">有新消息待处理</span>
        </article>

        <article class="memory-stat" data-testid="memory-stat-documents">
          <span class="stat-label">知识文档（已入库）</span>
          <span v-if="!aggregate" class="stat-unavailable">{{ UNAVAILABLE }}</span>
          <span v-else class="stat-value">{{ formatNumber(aggregate.documents) }}<small>件</small></span>
          <span class="stat-sub">只统计已就绪的资料；不含日记与图库</span>
        </article>

        <article class="memory-stat" data-testid="memory-stat-chunks">
          <span class="stat-label">片段 / 向量</span>
          <span v-if="!aggregate" class="stat-unavailable">{{ UNAVAILABLE }}</span>
          <span v-else class="stat-pairs">
            <span><strong>{{ formatNumber(aggregate.chunks) }}</strong><small>段</small></span>
            <span><strong>{{ formatNumber(aggregate.vectors) }}</strong><small>个向量</small></span>
          </span>
          <span class="stat-sub">已切块 / 已生成向量</span>
        </article>

        <article class="memory-stat" data-testid="memory-stat-pending">
          <span class="stat-label">待补 / 失败</span>
          <span v-if="!aggregate" class="stat-unavailable">{{ UNAVAILABLE }}</span>
          <span v-else class="stat-pairs">
            <span><strong :class="{ warn: aggregate.missing > 0 }">{{ formatNumber(aggregate.missing) }}</strong><small>待补</small></span>
            <span><strong :class="{ warn: aggregate.failed > 0 }">{{ formatNumber(aggregate.failed) }}</strong><small>失败</small></span>
          </span>
          <span class="stat-sub">缺向量的片段 / 处理失败的资料</span>
        </article>

        <article class="memory-stat wide" data-testid="memory-stat-storage">
          <span class="stat-label">存储占用</span>
          <span v-if="knowledgeBytes === null" class="stat-unavailable">{{ UNAVAILABLE }}</span>
          <span v-else class="stat-value">{{ formatBytes(knowledgeBytes) }}</span>
          <span class="stat-sub">知识资料原件（不含日记与图库；图库占用在图库页查看）</span>
        </article>
      </section>

      <div
        v-if="partialFailed"
        class="memory-banner"
        data-testid="memory-partial-failure"
      >
        <span>部分数据暂时不可用：{{ failedSources.join('、') }}，对应数字已显示「状态不可用」。</span>
        <button type="button" :disabled="refreshing" @click="refresh">重试</button>
      </div>
      <div
        v-else-if="allFailed"
        class="memory-banner"
        data-testid="memory-load-failure"
      >
        <span>记忆状态读取失败：请确认后端可达后重试（不会用 0 冒充数据）。</span>
        <button type="button" :disabled="refreshing" @click="refresh">重试</button>
      </div>

      <section class="memory-entries" aria-label="相关入口">
        <button class="memory-entry" type="button" data-testid="memory-gallery-entry" @click="openGallery">
          <strong>图库</strong>
          <small>收藏与导入的图片单独管理，不混进资料列表</small>
          <span>进入图库 →</span>
        </button>
        <div class="memory-entry static" data-testid="memory-diary-entry">
          <strong>日记</strong>
          <small>每天写下的内容单独成库；手机端暂不提供日记编辑</small>
          <span class="muted">请在电脑端打开日记 →</span>
        </div>
      </section>

      <section class="memory-files" aria-label="知识资料">
        <div class="files-head">
          <h2>知识资料</h2>
          <span
            v-if="sources.files === 'ready'"
            class="files-count"
            data-testid="memory-files-count"
          >
            共 {{ formatNumber(filesTotal) }} 条<template v-if="hasMore">，已加载 {{ documents.length }} 条</template>
          </span>
        </div>

        <div v-if="tableLibraries.length" class="library-chips" data-no-swipe>
          <button
            type="button"
            class="chip"
            :class="{ active: libraryFilter === '' }"
            @click="setLibraryFilter('')"
          >全部</button>
          <button
            v-for="lib in tableLibraries"
            :key="lib.library_id"
            type="button"
            class="chip"
            :class="{ active: libraryFilter === lib.library_id }"
            :data-testid="`memory-filter-${lib.library_id}`"
            @click="setLibraryFilter(lib.library_id)"
          >{{ lib.name }}</button>
        </div>

        <p v-if="sources.files === 'loading'" class="files-hint">正在读取知识资料…</p>
        <div v-else-if="sources.files === 'unavailable'" class="files-hint" data-testid="memory-files-unavailable">
          知识资料读取失败：请确认后端可达后重试。
          <button type="button" :disabled="refreshing" @click="refresh">重试</button>
        </div>
        <p v-else-if="!documents.length" class="files-hint" data-testid="memory-files-empty">
          {{ libraryFilter ? '这个知识库里还没有资料。' : '还没有知识资料；上传入口在电脑端。' }}
        </p>
        <template v-else>
          <p v-if="failedCount" class="files-warn" data-testid="memory-files-failed">
            有 {{ failedCount }} 件资料处理失败，已在状态列标出。
          </p>
          <ul class="file-list">
            <li
              v-for="doc in documents"
              :key="doc.doc_id"
              class="file-row"
              data-testid="memory-file-item"
            >
              <div class="file-main">
                <span class="file-name" :title="doc.filename || doc.doc_id">
                  {{ doc.filename || doc.doc_id }}
                </span>
                <span class="file-meta">
                  {{ libraryNames[String(doc.library_id || 'default')] || '默认知识库' }}
                  · {{ formatBytes(numeric(doc.size)) }}
                  · {{ formatDate(doc.updated_at) }}
                </span>
              </div>
              <span class="file-status" :class="statusClass(doc.status)">
                {{ statusLabel(doc.status) }}
              </span>
            </li>
          </ul>
          <p v-if="loadMoreFailed" class="files-warn" data-testid="memory-files-more-failed">
            下一页加载失败，已加载的 {{ documents.length }} 条照常显示。
            <button type="button" :disabled="loadingMore" @click="showMore">重试</button>
          </p>
          <button
            v-if="hasMore"
            class="files-more"
            type="button"
            data-testid="memory-files-more"
            :disabled="loadingMore"
            @click="showMore"
          >{{ loadingMore ? '加载中…' : '显示更多' }}</button>
        </template>
      </section>

      <p class="memory-note">
        手机端只读：建库、修改库设置、上传资料与按库重建仍在电脑端。
      </p>
    </main>
  </div>
</template>

<style scoped>
.memory-shell {
  position: fixed;
  inset: 0;
  /* 低于图库覆盖层（75），从记忆页进入图库时图库在上；关闭后回到记忆页 */
  z-index: 73;
  display: flex;
  flex-direction: column;
  padding-top: var(--safe-top);
  background:
    radial-gradient(110% 46% at 100% 0%, rgba(236, 127, 107, 0.10), transparent 62%),
    linear-gradient(180deg, var(--plum-deep), var(--bg));
}

.memory-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
}

.memory-title {
  flex: 1;
  font-size: 17px;
  font-weight: 600;
}

.memory-refresh {
  padding: 6px 12px;
  border-radius: 9px;
  border: 1px solid var(--border);
  color: var(--text-dim);
  font-size: 12.5px;
}

.memory-refresh:disabled {
  opacity: 0.5;
}

.memory-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 12px calc(20px + var(--safe-bottom));
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.memory-desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-dim);
}

.memory-loading {
  padding: 22px 12px;
  text-align: center;
  font-size: 12.5px;
  color: var(--text-dim);
  border: 1px dashed var(--border);
  border-radius: 12px;
}

.memory-stats {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.memory-stat {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: var(--panel);
}

.memory-stat.wide {
  grid-column: 1 / -1;
}

.memory-stat::before {
  content: '';
  width: 20px;
  height: 2px;
  border-radius: 2px;
  background: var(--accent-warm);
  margin-bottom: 2px;
}

.stat-label {
  font-size: 11.5px;
  color: var(--text-dim);
}

.stat-value {
  font-size: 22px;
  font-weight: 700;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}

.stat-value small,
.stat-pairs small {
  margin-left: 3px;
  font-size: 11px;
  font-weight: 400;
  color: var(--text-dim);
}

.stat-pairs {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 18px;
  font-variant-numeric: tabular-nums;
}

.stat-pairs strong {
  font-size: 19px;
}

.stat-pairs .warn,
.stat-sub .warn {
  color: var(--warn);
}

.stat-sub {
  font-size: 11px;
  line-height: 1.45;
  color: var(--text-dim);
}

.stat-unavailable {
  font-size: 14px;
  font-weight: 600;
  color: var(--warn);
}

.stat-flag {
  align-self: flex-start;
  font-size: 11px;
  color: var(--accent-warm);
}

.memory-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid rgba(232, 189, 133, 0.32);
  background: rgba(232, 189, 133, 0.10);
  color: var(--warn);
  font-size: 12px;
}

.memory-banner button,
.files-hint button,
.files-warn button {
  flex: none;
  padding: 3px 10px;
  border-radius: 8px;
  border: 1px solid var(--border);
  color: var(--text);
  font-size: 11.5px;
}

.memory-entries {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.memory-entry {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  padding: 10px 12px;
  text-align: left;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--text);
}

.memory-entry strong {
  font-size: 13.5px;
}

.memory-entry small {
  font-size: 11px;
  line-height: 1.45;
  color: var(--text-dim);
}

.memory-entry span {
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--accent-warm);
}

.memory-entry.static span.muted {
  color: var(--text-faint);
}

.memory-entry:active {
  background: var(--panel-2);
}

.memory-files {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: var(--panel);
}

.files-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}

.files-head h2 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}

.files-count {
  font-size: 11px;
  color: var(--text-faint);
}

.library-chips {
  display: flex;
  gap: 6px;
  overflow-x: auto;
  padding-bottom: 2px;
}

.chip {
  flex: none;
  padding: 4px 10px;
  border-radius: 99px;
  border: 1px solid var(--border);
  color: var(--text-dim);
  font-size: 12px;
}

.chip.active {
  border-color: var(--accent-warm);
  color: var(--accent-warm);
  background: rgba(236, 127, 107, 0.10);
}

.files-hint,
.files-warn {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-dim);
}

.files-warn {
  color: var(--warn);
}

.file-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
}

.file-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 0;
  border-bottom: 1px dashed var(--border-soft);
}

.file-row:last-child {
  border-bottom: none;
}

.file-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.file-name {
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.file-meta {
  font-size: 10.5px;
  color: var(--text-faint);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.file-status {
  flex: none;
  padding: 1px 7px;
  border-radius: 99px;
  font-size: 10.5px;
  border: 1px solid var(--border);
  color: var(--text-dim);
}

.file-status.ok {
  border-color: rgba(127, 206, 159, 0.4);
  color: var(--ok);
}

.file-status.bad {
  border-color: rgba(240, 129, 150, 0.42);
  color: var(--danger);
}

.files-more {
  align-self: center;
  padding: 6px 14px;
  border-radius: 99px;
  border: 1px solid var(--border);
  color: var(--text-dim);
  font-size: 12px;
}

.files-more:disabled {
  opacity: 0.5;
}

.memory-note {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--text-faint);
}
</style>
