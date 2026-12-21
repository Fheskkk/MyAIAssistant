<script setup lang="ts">
/**
 * 安卓记忆页（覆盖层，从「我的 → 记忆与知识」进入）。
 *
 * 与电脑端第三批同口径：数字卡 + 资料列表 + 日记/图库入口。
 * - GET /recall/status → 对话原文索引（条数 / 切块 / 向量）；
 * - GET /knowledge/libraries?include=index → 逐库索引计数；
 * - GET /knowledge/files → 知识资料列表（服务端已排除日记与图库），键集游标分页。
 *
 * 分页口径（.agent/docs/notes/design/knowledge-api.md §2.1.1）：
 * - 列表按 next_cursor 逐页累积，末页（next_cursor=null）停止；筛选交给服务端
 *   （library_id / q / status），不对已加载页本地过滤/统计；
 * - 「共 N 条」读 total、「失败 N 件」读 status=failed 的 total、「存储占用」用
 *   ?limit=1 读 total_bytes，三者都是过滤后全库口径，不遍历已加载条目累加；
 * - 刷新或筛选变化一律回到第一页重新取，避免累积页里残留已删除条目。
 *
 * 删除口径（同文档 §4，统一最近删除）：
 * - 唯一入口 DELETE /knowledge/files/{doc_id}（无 confirm），删前二次确认；删除 =
 *   移入最近删除（原件进 data/knowledge_trash/<库>/，保留期内可恢复），清空或到期才永久删除；
 * - 200 → 本地立即移除该 doc，并按服务端重算 total / total_bytes（失败则保留本地扣除）；
 *   404 视为已删除，同样移除；403 library_readonly / 409 library_directory_managed 不重试；
 *   503 pg_failed 保留条目可重试；
 * - 日记库资料只读，不提供删除入口。
 *
 * 最近删除覆盖层：GET /knowledge/trash 列出所有用户库的已删资料、图库照片与自建库；
 * POST /knowledge/trash/{doc_id}/restore 恢复资料/照片；POST
 * /knowledge/libraries/{library_id}/trash/restore 恢复整库；DELETE /knowledge/trash?confirm=1
 * 清空（永久删除原件并释放空间，二次确认）。
 *
 * 任一来源失败或字段缺席 = 对应数字显示「状态不可用」，不用 0 冒充。
 * 手机端不建库、不改库设置、不做按库重建；知识库管理仍在电脑端。
 */
import { computed, onMounted, ref } from 'vue'

import { apiRequest } from '../api/client'
import {
  KNOWLEDGE_FAILURE_TEXT,
  KNOWLEDGE_PAGE_SIZE,
  deleteKnowledgeFile,
  knowledgeFailure,
  listKnowledgeFiles,
  listKnowledgeTrash,
  purgeKnowledgeTrash,
  restoreKnowledgeLibrary,
  restoreKnowledgeTrashItem,
  type KnowledgeDocumentRow,
  type KnowledgeFailure,
  type KnowledgeTrashItem,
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
/** 日记库只读：服务端删资料会 403 library_readonly，资料面也不给删除入口。 */
const READONLY_LIBRARIES = ['diary']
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
/** 列表失败分类：410 旧入口只提示升级，不给「重试」误导。 */
const filesFailure = ref<KnowledgeFailure | null>(null)
/** 待二次确认删除的条目（null = 无确认框）。 */
const pendingDelete = ref<KnowledgeDocumentRow | null>(null)
const deleting = ref(false)
/** 删除成功/已不存在的即时提示。 */
const deleteNotice = ref('')
/** 删除失败：保留条目，按分类决定是否给「重试」。 */
const deleteIssue = ref<{
  doc: KnowledgeDocumentRow
  kind: KnowledgeFailure
  text: string
  retryable: boolean
} | null>(null)

/** 列表请求代次：筛选变化/刷新会让旧请求的结果作废（防止乱序覆盖）。 */
let filesRequestId = 0

// ── 最近删除（统一回收站覆盖层） ──
const showTrash = ref(false)
const trashItems = ref<KnowledgeTrashItem[]>([])
const trashNextCursor = ref<string | null>(null)
const trashRetentionDays = ref(30)
const trashLoading = ref(false)
const trashLoadingMore = ref(false)
const trashError = ref('')
const trashNotice = ref('')
/** 正在恢复的条目键（trash_id）；空串 = 无。 */
const trashBusy = ref('')
/** 清空最近删除的二次确认态。 */
const pendingPurgeTrash = ref(false)
const purgingTrash = ref(false)
let trashRequestId = 0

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
    filesFailure.value = null
    sources.value.files = 'ready'
  } catch (error) {
    if (requestId !== filesRequestId) return
    documents.value = []
    filesTotal.value = null
    nextCursor.value = null
    filesFailure.value = knowledgeFailure(error)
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
  filesFailure.value = null
  await Promise.all([loadFirstFilesPage(requestId), loadFilesSummary(requestId)])
}

async function refresh(): Promise<void> {
  if (refreshing.value) return
  refreshing.value = true
  deleteIssue.value = null
  deleteNotice.value = ''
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
  deleteIssue.value = null
  deleteNotice.value = ''
  void resetFiles()
}

/** 列表失败文案：410 旧入口直接说「升级」，其余提示可重试。 */
const filesFailureText = computed(() => {
  if (filesFailure.value === 'endpoint_gone') {
    return KNOWLEDGE_FAILURE_TEXT.endpoint_gone
  }
  return '知识资料读取失败：请确认后端可达后重试。'
})
const filesRetryable = computed(() => filesFailure.value !== 'endpoint_gone')

function docLabel(doc: KnowledgeDocumentRow): string {
  return doc.filename || doc.doc_id
}

/** 日记等只读库的资料不提供删除入口（服务端也会 403 library_readonly）。 */
function canDelete(doc: KnowledgeDocumentRow): boolean {
  return !READONLY_LIBRARIES.includes(String(doc.library_id || 'default'))
}

/** 删除前二次确认：文案写明移入最近删除、保留期内可恢复。 */
function askDelete(doc: KnowledgeDocumentRow): void {
  if (!canDelete(doc) || deleting.value) return
  deleteIssue.value = null
  deleteNotice.value = ''
  pendingDelete.value = doc
}

function cancelDelete(): void {
  if (deleting.value) return
  pendingDelete.value = null
}

/**
 * 本地移除 + 扣减计数：不等重新拉全量。
 * 服务端随后以 limit=1 复核 total / total_bytes（失败则保留本地扣除，不复活条目）。
 */
function removeLocal(doc: KnowledgeDocumentRow): void {
  const before = documents.value.length
  documents.value = documents.value.filter((item) => item.doc_id !== doc.doc_id)
  if (documents.value.length === before) return
  if (filesTotal.value !== null && filesTotal.value > 0) filesTotal.value -= 1
  const size = numeric(doc.size)
  if (knowledgeBytes.value !== null && size !== null) {
    knowledgeBytes.value = Math.max(0, knowledgeBytes.value - size)
  }
}

/** 删除后按服务端重算：过滤后 total、全库 total_bytes、失败件数。 */
async function syncCounters(): Promise<void> {
  const requestId = filesRequestId
  try {
    const page = await listKnowledgeFiles({ ...filterQuery(), limit: 1 })
    if (requestId !== filesRequestId) return
    filesTotal.value = page.total
    // total_bytes 是「全部资料」口径，只有无库筛选时才与当前视图一致
    if (!libraryFilter.value) knowledgeBytes.value = page.total_bytes
  } catch {
    /* 保留本地扣除，不把已删除条目加回来 */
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
    /* 失败件数保持原值 */
  }
}

/**
 * 执行删除（移入最近删除）：200 / 404 → 移除；403/409 不重试；503 及其他 → 保留条目可重试。
 * 其余（410 旧入口）提示升级，不给重试。
 */
async function performDelete(doc: KnowledgeDocumentRow): Promise<void> {
  if (deleting.value) return
  deleting.value = true
  pendingDelete.value = null
  deleteIssue.value = null
  try {
    const result = await deleteKnowledgeFile(doc.doc_id)
    const days = Number.isFinite(Number(result?.retention_days))
      && Number(result?.retention_days) > 0 ? Number(result?.retention_days) : 30
    removeLocal(doc)
    deleteNotice.value = `已将「${docLabel(doc)}」移入最近删除：${days} 天内可恢复，`
      + '清空或到期后才会永久删除并释放空间。'
    void syncCounters()
  } catch (error) {
    const kind = knowledgeFailure(error)
    if (kind === 'not_found') {
      removeLocal(doc)
      deleteNotice.value = `「${docLabel(doc)}」已不存在，已从列表移除。`
      void syncCounters()
    } else if (kind === 'library_readonly' || kind === 'directory_managed'
      || kind === 'endpoint_gone') {
      deleteIssue.value = {
        doc,
        kind,
        text: KNOWLEDGE_FAILURE_TEXT[kind],
        retryable: false,
      }
    } else {
      deleteIssue.value = {
        doc,
        kind,
        text: kind === 'pg_failed'
          ? KNOWLEDGE_FAILURE_TEXT.pg_failed
          : `${KNOWLEDGE_FAILURE_TEXT.unknown}（${docLabel(doc)}）`,
        retryable: true,
      }
    }
  } finally {
    deleting.value = false
  }
}

function confirmDelete(): void {
  const doc = pendingDelete.value
  if (!doc) return
  void performDelete(doc)
}

/** 503 等可重试失败：条目仍在列表里，重试即再删一次（已确认过，不再二次确认）。 */
function retryDelete(): void {
  const issue = deleteIssue.value
  if (!issue || !issue.retryable) return
  void performDelete(issue.doc)
}

function dismissDeleteIssue(): void {
  deleteIssue.value = null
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

// ── 最近删除（统一回收站） ──

function trashTitle(item: KnowledgeTrashItem): string {
  if (item.item_type === 'library') {
    return item.filename || item.library_name || item.library_id
  }
  return item.filename || item.doc_id || item.trash_id
}

function trashTypeLabel(item: KnowledgeTrashItem): string {
  if (item.item_type === 'library') return '知识库'
  if (item.item_type === 'gallery') return '图库照片'
  return '资料文件'
}

function trashDays(item: KnowledgeTrashItem): number {
  const value = Number(item.days_remaining)
  return Number.isFinite(value) && value > 0 ? Math.floor(value) : 0
}

function describeTrashError(error: unknown): string {
  const code = error && typeof error === 'object'
    ? String((error as { code?: unknown }).code || '')
    : ''
  if (code === 'library_name_conflict') {
    return '已有同名知识库，请先在电脑端给在用的同名库改名后再恢复（数据仍在最近删除里）。'
  }
  if (code === 'document_not_found' || code === 'item_not_found'
    || code === 'not_found') {
    return '这条最近删除记录已不存在（可能已恢复或已到期清理）。'
  }
  if (code === 'confirm_required') return '清空最近删除需要显式确认，请重试。'
  if (error instanceof Error && error.message) return error.message
  return '操作失败，请稍后重试'
}

async function loadTrashFirst(): Promise<void> {
  const requestId = ++trashRequestId
  trashLoading.value = true
  trashLoadingMore.value = false
  trashError.value = ''
  trashItems.value = []
  trashNextCursor.value = null
  try {
    const page = await listKnowledgeTrash({ limit: KNOWLEDGE_PAGE_SIZE })
    if (requestId !== trashRequestId) return
    trashItems.value = page.items
    trashNextCursor.value = page.next_cursor
    trashRetentionDays.value = page.retention_days
    if (page.purged_expired > 0) {
      trashNotice.value = `已自动清理 ${page.purged_expired} 条到期条目并释放空间`
    }
  } catch (error) {
    if (requestId !== trashRequestId) return
    trashError.value = describeTrashError(error)
  } finally {
    if (requestId === trashRequestId) trashLoading.value = false
  }
}

async function loadMoreTrash(): Promise<void> {
  const cursor = trashNextCursor.value
  if (!cursor || trashLoading.value || trashLoadingMore.value) return
  const requestId = trashRequestId
  trashLoadingMore.value = true
  try {
    const page = await listKnowledgeTrash({
      limit: KNOWLEDGE_PAGE_SIZE,
      cursor,
    })
    if (requestId !== trashRequestId) return
    const seen = new Set(trashItems.value.map((item) => item.trash_id))
    trashItems.value = [
      ...trashItems.value,
      ...page.items.filter((item) => !seen.has(item.trash_id)),
    ]
    trashNextCursor.value = page.next_cursor
  } catch (error) {
    if (requestId === trashRequestId) trashError.value = describeTrashError(error)
  } finally {
    if (requestId === trashRequestId) trashLoadingMore.value = false
  }
}

function openTrash(): void {
  showTrash.value = true
  pendingPurgeTrash.value = false
  trashNotice.value = ''
  trashError.value = ''
  void loadTrashFirst()
}

function closeTrash(): void {
  if (purgingTrash.value) return
  showTrash.value = false
  pendingPurgeTrash.value = false
}

async function restoreTrashItem(item: KnowledgeTrashItem): Promise<void> {
  if (trashBusy.value || purgingTrash.value) return
  trashBusy.value = item.trash_id
  trashError.value = ''
  trashNotice.value = ''
  try {
    if (item.item_type === 'library') {
      const result = await restoreKnowledgeLibrary(item.library_id)
      trashNotice.value = `已恢复知识库「${result.name || trashTitle(item)}」`
        + (result.documents_restored > 0 ? `（${result.documents_restored} 份资料）` : '')
    } else {
      if (!item.doc_id) throw new Error('缺少资料标识')
      await restoreKnowledgeTrashItem(item.doc_id)
      trashNotice.value = `已恢复「${trashTitle(item)}」到「${item.library_name || item.library_id}」`
    }
    trashItems.value = trashItems.value.filter((row) => row.trash_id !== item.trash_id)
    void resetFiles()
    void loadLibraries()
  } catch (error) {
    trashError.value = describeTrashError(error)
  } finally {
    trashBusy.value = ''
  }
}

async function purgeTrashConfirm(): Promise<void> {
  if (!pendingPurgeTrash.value) {
    pendingPurgeTrash.value = true
    return
  }
  if (purgingTrash.value) return
  purgingTrash.value = true
  trashError.value = ''
  trashNotice.value = ''
  try {
    const result = await purgeKnowledgeTrash()
    const libs = Number(result.libraries_removed || 0)
    trashNotice.value = `已永久删除 ${result.documents_removed} 份资料`
      + (libs > 0 ? `、${libs} 个知识库` : '')
      + `，释放 ${formatBytes(result.bytes_freed)}`
    trashItems.value = []
    trashNextCursor.value = null
    pendingPurgeTrash.value = false
    void resetFiles()
    void loadLibraries()
  } catch (error) {
    trashError.value = describeTrashError(error)
  } finally {
    purgingTrash.value = false
  }
}

function cancelPurgeTrash(): void {
  pendingPurgeTrash.value = false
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
        <span v-if="filesFailure === 'endpoint_gone'">
          知识资料接口已下线（410），请把服务端与安卓端升级到同一版本；其他数据照常显示。
        </span>
        <span v-else>部分数据暂时不可用：{{ failedSources.join('、') }}，对应数字已显示「状态不可用」。</span>
        <button
          v-if="filesFailure !== 'endpoint_gone'"
          type="button"
          :disabled="refreshing"
          @click="refresh"
        >重试</button>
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
        <button class="memory-entry" type="button" data-testid="memory-trash-entry" @click="openTrash">
          <strong>最近删除</strong>
          <small>已删的资料、图库照片与知识库，保留期内可恢复</small>
          <span>查看最近删除 →</span>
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
          {{ filesFailureText }}
          <button
            v-if="filesRetryable"
            type="button"
            :disabled="refreshing"
            @click="refresh"
          >重试</button>
        </div>
        <p v-else-if="!documents.length" class="files-hint" data-testid="memory-files-empty">
          {{ libraryFilter ? '这个知识库里还没有资料。' : '还没有知识资料；上传入口在电脑端。' }}
        </p>
        <template v-else>
          <p v-if="failedCount" class="files-warn" data-testid="memory-files-failed">
            有 {{ failedCount }} 件资料处理失败，已在状态列标出。
          </p>
          <p v-if="deleteNotice" class="files-note" data-testid="memory-delete-notice">
            {{ deleteNotice }}
          </p>
          <div
            v-if="deleteIssue"
            class="files-warn delete-issue"
            data-testid="memory-delete-issue"
          >
            <span>{{ deleteIssue.text }}</span>
            <button
              v-if="deleteIssue.retryable"
              type="button"
              data-testid="memory-delete-retry"
              :disabled="deleting"
              @click="retryDelete"
            >{{ deleting ? '删除中…' : '重试' }}</button>
            <button
              v-else
              type="button"
              data-testid="memory-delete-dismiss"
              @click="dismissDeleteIssue"
            >知道了</button>
          </div>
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
              <button
                v-if="canDelete(doc)"
                class="file-delete"
                type="button"
                data-testid="memory-file-delete"
                :disabled="deleting"
                @click="askDelete(doc)"
              >删除</button>
              <span
                v-else
                class="file-readonly"
                data-testid="memory-file-readonly"
              >只读</span>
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
        手机端可删除资料（移入最近删除，保留期内可恢复），也可在「最近删除」里恢复或清空；
        不建库、不改库设置、不上传资料，这些仍在电脑端。
      </p>
    </main>

    <!-- 最近删除覆盖层：统一回收站（资料 / 图库照片 / 自建库） -->
    <div
      v-if="showTrash"
      class="trash-overlay"
      role="dialog"
      aria-label="最近删除"
      data-testid="memory-trash-overlay"
      data-no-swipe
    >
      <header class="memory-header">
        <button
          class="icon-btn"
          type="button"
          aria-label="返回"
          data-testid="memory-trash-close"
          @click="closeTrash"
        >←</button>
        <span class="memory-title">最近删除</span>
        <button
          class="memory-refresh"
          type="button"
          data-testid="memory-trash-refresh"
          :disabled="trashLoading"
          @click="loadTrashFirst"
        >{{ trashLoading ? '刷新中…' : '刷新' }}</button>
      </header>
      <main class="trash-body">
        <p class="memory-desc">
          删掉的资料、图库照片与自建知识库会在这里保留 {{ trashRetentionDays }} 天；恢复后回到原库，
          到期或清空后永久删除原件并释放空间。
        </p>
        <div class="trash-actions">
          <button
            type="button"
            class="trash-purge"
            :class="{ danger: pendingPurgeTrash }"
            data-testid="memory-trash-purge"
            :disabled="purgingTrash || trashLoading || !trashItems.length"
            @click="purgeTrashConfirm"
          >
            {{ purgingTrash ? '清空中…' : pendingPurgeTrash ? '确认清空（永久删除）' : '清空最近删除' }}
          </button>
          <button
            v-if="pendingPurgeTrash"
            type="button"
            class="trash-cancel"
            data-testid="memory-trash-purge-cancel"
            :disabled="purgingTrash"
            @click="cancelPurgeTrash"
          >取消</button>
        </div>
        <p v-if="pendingPurgeTrash" class="trash-warn" data-testid="memory-trash-purge-note">
          将永久删除最近删除里的全部原件、切片与向量并释放空间，不可恢复。
        </p>
        <p v-if="trashNotice" class="files-note" data-testid="memory-trash-notice">{{ trashNotice }}</p>
        <p v-if="trashError" class="files-warn" data-testid="memory-trash-error">{{ trashError }}</p>
        <p v-if="trashLoading && !trashItems.length" class="files-hint">正在读取最近删除…</p>
        <p v-else-if="!trashItems.length && !trashError" class="files-hint" data-testid="memory-trash-empty">
          最近删除是空的。
        </p>
        <template v-else>
          <ul class="file-list">
            <li
              v-for="item in trashItems"
              :key="item.trash_id"
              class="file-row"
              data-testid="memory-trash-item"
              :data-item-type="item.item_type"
            >
              <div class="file-main">
                <span class="file-name" :title="trashTitle(item)">{{ trashTitle(item) }}</span>
                <span class="file-meta">
                  {{ item.library_name || item.library_id }} · {{ trashTypeLabel(item) }}
                  · {{ item.item_type === 'library' && item.document_count
                    ? `${item.document_count} 份资料` : formatBytes(item.size) }}
                  · 剩余 {{ trashDays(item) }} 天
                </span>
              </div>
              <button
                type="button"
                class="file-delete trash-restore"
                data-testid="memory-trash-restore"
                :disabled="trashBusy === item.trash_id || purgingTrash"
                @click="restoreTrashItem(item)"
              >
                {{ trashBusy === item.trash_id
                  ? '恢复中…'
                  : item.item_type === 'library' ? '恢复整库' : '恢复' }}
              </button>
            </li>
          </ul>
          <button
            v-if="trashNextCursor"
            type="button"
            class="files-more"
            data-testid="memory-trash-more"
            :disabled="trashLoadingMore"
            @click="loadMoreTrash"
          >{{ trashLoadingMore ? '加载中…' : '显示更多' }}</button>
        </template>
      </main>
    </div>

    <!-- 删除资料二次确认：移入最近删除，保留期内可恢复 -->
    <div
      v-if="pendingDelete"
      class="memory-dialog-backdrop"
      data-no-swipe
      @click.self="cancelDelete"
    >
      <div
        class="memory-dialog"
        role="alertdialog"
        aria-label="删除知识资料"
        data-testid="memory-delete-confirm"
      >
        <h3>删除这份资料？</h3>
        <p class="dialog-target" data-testid="memory-delete-target">
          {{ pendingDelete.filename || pendingDelete.doc_id }}
        </p>
        <p class="dialog-copy">
          会移入最近删除（保留期内可恢复），列表与检索里不再出现；
          清空或到期后才会永久删除原件、切片与向量并释放空间。
        </p>
        <div class="dialog-actions">
          <button
            type="button"
            data-testid="memory-delete-cancel"
            :disabled="deleting"
            @click="cancelDelete"
          >取消</button>
          <button
            type="button"
            class="danger"
            data-testid="memory-delete-confirm-yes"
            :disabled="deleting"
            @click="confirmDelete"
          >{{ deleting ? '删除中…' : '删除' }}</button>
        </div>
      </div>
    </div>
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

.file-delete {
  flex: none;
  padding: 3px 9px;
  border-radius: 8px;
  border: 1px solid var(--border);
  color: var(--danger);
  font-size: 11.5px;
}

.file-delete:disabled {
  opacity: 0.5;
}

.file-readonly {
  flex: none;
  padding: 2px 8px;
  border-radius: 99px;
  border: 1px dashed var(--border);
  color: var(--text-faint);
  font-size: 10.5px;
}

.files-note {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--ok);
}

.delete-issue {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.memory-dialog-backdrop {
  position: fixed;
  inset: 0;
  z-index: 76;
  display: flex;
  align-items: flex-end;
  background: rgba(18, 12, 24, 0.55);
}

.memory-dialog {
  width: 100%;
  padding: 16px 16px calc(16px + var(--safe-bottom));
  border-radius: 16px 16px 0 0;
  border: 1px solid var(--border);
  background: var(--panel);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.memory-dialog h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
}

.dialog-target {
  margin: 0;
  font-size: 13px;
  overflow-wrap: anywhere;
  color: var(--accent-warm);
}

.dialog-copy {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-dim);
}

.dialog-actions {
  display: flex;
  gap: 8px;
  margin-top: 4px;
}

.dialog-actions button {
  flex: 1;
  padding: 10px;
  border-radius: 10px;
  border: 1px solid var(--border);
  color: var(--text);
  font-size: 13px;
}

.dialog-actions button.danger {
  border-color: rgba(240, 129, 150, 0.5);
  color: var(--danger);
  background: rgba(240, 129, 150, 0.10);
}

.dialog-actions button:disabled {
  opacity: 0.5;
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

/* 最近删除覆盖层（在记忆页之上、删除确认框之下） */
.trash-overlay {
  position: fixed;
  inset: 0;
  /* 在记忆页内容之上、删除确认弹窗（76）之下 */
  z-index: 74;
  display: flex;
  flex-direction: column;
  padding-top: var(--safe-top);
  background:
    radial-gradient(110% 46% at 100% 0%, rgba(236, 127, 107, 0.10), transparent 62%),
    linear-gradient(180deg, var(--plum-deep), var(--bg));
}

.trash-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 12px calc(20px + var(--safe-bottom));
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.trash-actions {
  display: flex;
  gap: 8px;
}

.trash-purge,
.trash-cancel {
  padding: 7px 12px;
  border-radius: 9px;
  border: 1px solid var(--border);
  color: var(--warn);
  font-size: 12.5px;
}

.trash-purge.danger {
  border-color: rgba(240, 129, 150, 0.55);
  color: var(--danger);
  background: rgba(240, 129, 150, 0.10);
}

.trash-purge:disabled,
.trash-cancel:disabled {
  opacity: 0.5;
}

.trash-warn {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--warn);
}

.trash-restore {
  color: var(--accent-warm);
}
</style>
