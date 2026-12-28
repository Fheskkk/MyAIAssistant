<script setup lang="ts">
/**
 * KnowledgeFilesTable —— 「知识资料」表格（记忆页多库模式 / 「知识库」页单库详情模式共用）。
 *
 * 列：文件名 / 所属库 / 类型 / 大小 / 更新时间 / 索引状态；支持按库筛选。
 * 数据源：`GET /knowledge/files`（唯一资料入口；键集游标分页；不传 `library_id`
 * 时服务端已排除内置日记库与图库，客户端不做本地过滤）。
 *
 * 分页口径：
 * - 列表按 `next_cursor` 逐页累积，「加载更多」只取下一页；`next_cursor=null` 即末页，停止加载；
 * - 按库筛选走 `library_id`（服务端过滤），切换筛选 = 回到第一页，不对已加载页做本地筛选；
 * - 总数用 `total`、占用用 `total_bytes`、失败数用 `status=failed` 的 `total`（都是全量口径）；
 * - 上传 / 删除 / 重建后回到第一页并刷新；不再有全量拉取路径。
 *
 * 删除：`DELETE /knowledge/files/{doc_id}`（无 confirm，移入「最近删除」，保留期内
 * 可恢复；到期或清空才永久删除并释放空间）。200 与 404 都从本地列表移除
 * （404 = 已经不存在）；403 `library_readonly` 不重试；409 `library_directory_managed`
 * 提示目录同步资料不可删；503 `pg_failed` 时条目保留、可稍后重试。不使用已下线的
 * `/knowledge/libraries/{id}/files*`。
 *
 * 更新时间：`Document` 目前不带 `updated_at`（服务端只有入库时间），本列按
 * 「不可用」降级显示「—」，不拿 `created_at` 冒充；字段补上后自动显示。
 */
import { computed, onMounted, ref, watch } from 'vue'
import {
  apiRequest,
  ApiError,
  authHeaders,
  currentApiBase,
  joinUrl,
  noteUnauthorized,
} from '../../api/client'
import { deleteKnowledgeFile, listKnowledgeFiles } from '../../api/knowledge'
import ErrorBanner from '../../components/ErrorBanner.vue'
import { connectionEpoch } from '../../stores/connectionEpoch'

/** 父级传入的库清单（只要标识与名字，避免和库实体类型耦合）。 */
interface LibraryOption {
  library_id: string
  name: string
}

interface KnowledgeDocument {
  doc_id: string
  filename: string
  library_id?: string | null
  content_type?: string | null
  ext?: string | null
  size?: number | null
  status: string
  error?: string | null
  chunk_count?: number | null
  created_at?: string | null
  updated_at?: string | null
}

interface KnowledgeDocumentDetail extends KnowledgeDocument {
  summary?: string | null
  preview?: string | null
  chunks?: { seq: number; text: string }[]
}

const props = defineProps<{
  /** 可归属/可筛选的库（父级已排除日记与图库；空 = 库清单不可用）。 */
  libraries: LibraryOption[]
  /** 库清单是否真的读到了（false = 按库筛选与上传归属降级）。 */
  librariesReady: boolean
  /** 单库模式：固定只看/只上传某个库（新「知识库」页右栏详情用）。
   *  不传（undefined）= 多库管理模式（记忆页的旧用法）；传空串 = 单库模式但未选库（上传被拒）。 */
  fixedLibraryId?: string
}>()

const emit = defineEmits<{ changed: [] }>()

const ACCEPT = '.txt,.md,.markdown,.pdf'
/** 请求页大小（服务端默认 50、上限 200）。 */
const PAGE_SIZE = 50
/** 不进普通资料的库选择器：日记与图库有自己的页面；default 已退役。 */
const EXCLUDED_LIBRARIES = ['diary', 'gallery', 'default']

/** 已累积的资料（跨页拼接，顺序即服务端顺序）。 */
const documents = ref<KnowledgeDocument[]>([])
/** 下一页游标；null = 末页。 */
const nextCursor = ref<string | null>(null)
/** 过滤后全量条数 / 原件字节 / 失败条数（全部由服务端给，不由已加载页推算）。 */
const total = ref<number | null>(null)
const totalBytes = ref<number | null>(null)
const failedTotal = ref<number | null>(null)
/** 空串 = 全部库。 */
const listLibrary = ref('')
const selectedLibrary = ref('')
const loading = ref(false)
const loadingMore = ref(false)
const loaded = ref(false)
const listError = ref('')
const moreError = ref('')
const uploading = ref(false)
const actionError = ref('')
const deleteNotice = ref('')
const pendingDelete = ref<string | null>(null)
const deleting = ref<string | null>(null)
const summaryDoc = ref<KnowledgeDocumentDetail | null>(null)
const summaryLoading = ref(false)
/** 请求代次：筛选切换/刷新时作废在途响应（含翻页）。 */
let requestSeq = 0
/** 单库模式判定：不传 fixedLibraryId（undefined）= 多库模式；传了（含空串）= 单库模式。 */
const isSingleLibraryMode = computed(() => props.fixedLibraryId !== undefined)

const libraryNames = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  for (const lib of props.libraries) map[lib.library_id] = lib.name
  return map
})

/** 库选择器排掉日记与图库：这两个库有自己的页面，不在这里筛选/上传。 */
const selectableLibraries = computed(() =>
  props.libraries.filter((lib) => !EXCLUDED_LIBRARIES.includes(lib.library_id)))

const totalCount = computed(() => total.value ?? documents.value.length)
const hasMore = computed(() => Boolean(nextCursor.value))
const failedCount = computed(() => failedTotal.value ?? 0)
/** 更新时间缺失只可能来自旧服务端：只有真的有「—」时才提示，不写死一句旧文案。 */
const missingUpdatedAt = computed(
  () => documents.value.filter((doc) => !doc.updated_at).length)
const allUpdatedAtMissing = computed(
  () => documents.value.length > 0 && missingUpdatedAt.value === documents.value.length)

const isEmpty = computed(
  () => loaded.value && !listError.value && documents.value.length === 0)
const isFilterEmpty = computed(
  () => !isSingleLibraryMode.value && isEmpty.value && Boolean(listLibrary.value))

function numeric(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function currentLibraryId(): string | null {
  if (isSingleLibraryMode.value) return (props.fixedLibraryId || '').trim() || null
  return listLibrary.value || null
}

function statusLabel(status: string): string {
  if (status === 'ready') return '已就绪'
  if (status === 'failed') return '处理失败'
  if (status === 'deleted') return '已删除'
  return '处理中'
}

function statusClass(status: string): string {
  if (status === 'ready') return 'badge-accent'
  if (status === 'failed') return 'badge-warn'
  return 'badge-purple'
}

function formatSize(size: number | null | undefined): string {
  if (size == null || Number.isNaN(Number(size))) return '—'
  const value = Number(size)
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`
}

/** 更新时间：接口未提供该字段时如实显示「—」。 */
function formatUpdated(doc: KnowledgeDocument): string {
  const raw = doc.updated_at
  if (!raw) return '—'
  const date = new Date(String(raw))
  if (Number.isNaN(date.getTime())) return '—'
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
    + ` ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function typeLabel(doc: KnowledgeDocument): string {
  const ext = String(doc.ext || '').trim()
  if (ext) return ext.toUpperCase()
  const mime = String(doc.content_type || '').trim()
  return mime || '—'
}

function libraryLabel(libraryId: string | null | undefined): string {
  const key = String(libraryId || '').trim()
  return libraryNames.value[key] || key || '未分库'
}

async function readErrorDetail(response: Response): Promise<string> {
  try {
    const data = (await response.json()) as { error?: unknown; detail?: unknown }
    // 后端错误信封是 {"error": "<稳定码>", "detail": "<中文提示>"}：优先中文 detail。
    for (const value of [data?.detail, data?.error]) {
      if (typeof value === 'string' && value) return value
    }
  } catch {
    /* 非 JSON 错误体：回落状态码文案 */
  }
  return ''
}

/**
 * 读取第一页：清空已累积的页、用服务端 `total` / `total_bytes` 作全量口径。
 * 切库、上传、删除、重建后都走这里（回到第一页，不保留旧页）。
 */
async function reload(): Promise<void> {
  const seq = ++requestSeq
  loading.value = true
  loadingMore.value = false
  listError.value = ''
  moreError.value = ''
  failedTotal.value = null
  // 回到第一页：先丢掉旧页，避免切库后还显示上一个库的资料。
  documents.value = []
  nextCursor.value = null
  total.value = null
  totalBytes.value = null
  loaded.value = false
  const libraryId = currentLibraryId()
  const failedTask = loadFailedTotal(seq, libraryId)
  try {
    const page = await listKnowledgeFiles({ library_id: libraryId, limit: PAGE_SIZE })
    if (seq !== requestSeq) return
    documents.value = Array.isArray(page?.documents) ? page.documents : []
    nextCursor.value = page?.next_cursor ?? null
    total.value = numeric(page?.total) ?? documents.value.length
    totalBytes.value = numeric(page?.total_bytes)
    loaded.value = true
  } catch (e) {
    if (seq !== requestSeq) return
    documents.value = []
    nextCursor.value = null
    total.value = null
    totalBytes.value = null
    listError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (seq === requestSeq) loading.value = false
  }
  await failedTask
}

/** 失败数取服务端 `status=failed` 的 `total`（全量），不数已加载页。 */
async function loadFailedTotal(seq: number, libraryId: string | null): Promise<void> {
  try {
    const page = await listKnowledgeFiles({
      library_id: libraryId, status: 'failed', limit: 1,
    })
    if (seq !== requestSeq) return
    failedTotal.value = numeric(page?.total) ?? 0
  } catch {
    // 失败统计读不到就不提示失败数（不拿本地已加载页冒充全量）。
    if (seq === requestSeq) failedTotal.value = null
  }
}

/** 取下一页并追加；末页（next_cursor=null）后不再发请求。 */
async function loadMore(): Promise<void> {
  const cursor = nextCursor.value
  if (!cursor || loading.value || loadingMore.value) return
  const seq = requestSeq
  loadingMore.value = true
  moreError.value = ''
  try {
    const page = await listKnowledgeFiles({
      library_id: currentLibraryId(), limit: PAGE_SIZE, cursor,
    })
    if (seq !== requestSeq) return
    const seen = new Set(documents.value.map((doc) => doc.doc_id))
    for (const doc of Array.isArray(page?.documents) ? page.documents : []) {
      if (seen.has(doc.doc_id)) continue
      seen.add(doc.doc_id)
      documents.value.push(doc)
    }
    nextCursor.value = page?.next_cursor ?? null
    total.value = numeric(page?.total) ?? total.value
    totalBytes.value = numeric(page?.total_bytes) ?? totalBytes.value
  } catch (e) {
    if (seq !== requestSeq) return
    moreError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (seq === requestSeq) loadingMore.value = false
  }
}

/** 上传单文件：必须已选定目标库（单库模式取 fixedLibraryId，多库模式取「归属」下拉）；结束后重读真实列表与统计。 */
async function upload(file: File): Promise<void> {
  if (uploading.value) return
  const targetLibrary = isSingleLibraryMode.value
    ? (props.fixedLibraryId || '').trim()
    : selectedLibrary.value.trim()
  if (!targetLibrary) {
    actionError.value = '请先选择要上传到的知识库'
    return
  }
  const epoch = connectionEpoch.value
  uploading.value = true
  actionError.value = ''
  try {
    const form = new FormData()
    form.append('file', file, file.name)
    form.append('library_id', targetLibrary)
    const response = await fetch(joinUrl(currentApiBase(), 'knowledge/files'), {
      method: 'POST',
      headers: authHeaders(),
      body: form,
    })
    if (epoch !== connectionEpoch.value) return // 旧档案迟到上传结果作废
    noteUnauthorized(response)
    if (!response.ok) {
      const detail = await readErrorDetail(response)
      actionError.value = detail || `上传失败（HTTP ${response.status}）`
      await reload()
      return
    }
    const body = (await response.json()) as { status?: string; error?: string }
    if (body?.status === 'failed') {
      actionError.value = body.error || '文档处理失败'
    }
    await reload()
    emit('changed')
  } catch {
    actionError.value = '上传失败：网络错误，请确认服务可达后重试'
  } finally {
    uploading.value = false
  }
}

function onFileChange(event: Event): void {
  const input = event.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (file) void upload(file)
  if (input) {
    try {
      input.value = ''
    } catch {
      /* jsdom 只读替身：清空失败无害 */
    }
  }
}

async function openSummary(docId: string): Promise<void> {
  summaryLoading.value = true
  actionError.value = ''
  try {
    summaryDoc.value = await apiRequest<KnowledgeDocumentDetail>(
      'GET',
      `knowledge/files/${docId}`,
    )
  } catch (e) {
    summaryDoc.value = null
    actionError.value = e instanceof Error ? e.message : String(e)
  } finally {
    summaryLoading.value = false
  }
}

function requestDelete(docId: string): void {
  pendingDelete.value = docId
  actionError.value = ''
  deleteNotice.value = ''
}

function cancelDelete(): void {
  pendingDelete.value = null
}

/** 从已加载列表移除（200 与 404 共用）；总数/占用同步扣减，再通知父页面刷新。 */
function removeDocument(docId: string): void {
  const index = documents.value.findIndex((doc) => doc.doc_id === docId)
  if (index >= 0) {
    const [removed] = documents.value.splice(index, 1)
    if (total.value !== null) total.value = Math.max(0, total.value - 1)
    const size = numeric(removed?.size)
    if (totalBytes.value !== null && size !== null) {
      totalBytes.value = Math.max(0, totalBytes.value - size)
    }
  }
  if (summaryDoc.value?.doc_id === docId) summaryDoc.value = null
}

function describeDeleteError(error: unknown): string {
  if (error instanceof ApiError) {
    const code = String(error.body?.error || '')
    if (error.status === 403 || code === 'library_readonly') {
      return '这条资料在只读库（日记）里，不能在这里删除'
    }
    if (code === 'library_directory_managed') {
      return '目录同步来的资料由源目录管理，不能移入最近删除（请改源目录里的文件）'
    }
    if (error.status === 503) {
      return '暂时无法删除：资料还在，请稍后重试'
    }
    return error.message
  }
  return error instanceof Error ? error.message : '删除失败'
}

async function confirmDelete(): Promise<void> {
  const docId = pendingDelete.value
  if (!docId) return
  deleting.value = docId
  actionError.value = ''
  deleteNotice.value = ''
  const target = documents.value.find((doc) => doc.doc_id === docId)
  try {
    const result = await deleteKnowledgeFile(docId)
    const days = Number(result?.retention_days ?? 30)
    pendingDelete.value = null
    removeDocument(docId)
    deleteNotice.value = `已把「${target?.filename || docId}」移入最近删除，`
      + `${Number.isFinite(days) && days > 0 ? days : 30} 天内可恢复；清空或到期后才会永久删除。`
    emit('changed')
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) {
      // 已经不存在 = 删除目标已达成：本地移除，不再重试。
      pendingDelete.value = null
      removeDocument(docId)
      emit('changed')
      return
    }
    actionError.value = describeDeleteError(e)
  } finally {
    deleting.value = null
  }
}

function clearFilter(): void {
  listLibrary.value = ''
}

/** 库清单到位/变化后保证「归属」指向一个真实存在、可上传的库。 */
function setSelectedFromLibraries(list: LibraryOption[]): void {
  const usable = list.filter((item) => !EXCLUDED_LIBRARIES.includes(item.library_id))
  if (!usable.length) {
    selectedLibrary.value = ''
    return
  }
  if (usable.some((item) => item.library_id === selectedLibrary.value)) return
  selectedLibrary.value = usable[0]?.library_id || ''
}

/** 上传入口是否可用：单库模式看 fixedLibraryId，多库模式看「归属」下拉是否选中。 */
const uploadDisabled = computed(() => uploading.value || !(
  isSingleLibraryMode.value
    ? (props.fixedLibraryId || '').trim()
    : selectedLibrary.value.trim()
))

// 切库 = 服务端过滤 + 回到第一页（不对已加载页做本地筛选）。
watch(listLibrary, () => {
  void reload()
})
watch(() => props.libraries, (list) => setSelectedFromLibraries(list))
// 单库模式切换所看/所传的库：清掉列表筛选与旧行的删除/摘要状态，回到第一页；
// requestSeq 递增会作废旧库在途响应与翻页，不串数据。
watch(() => props.fixedLibraryId, (next, prev) => {
  if (next === prev) return
  listLibrary.value = ''
  pendingDelete.value = null
  summaryDoc.value = null
  void reload()
})

onMounted(() => {
  void reload()
  setSelectedFromLibraries(props.libraries)
})

defineExpose({
  reload,
  loadMore,
  upload,
  onFileChange,
  openSummary,
  requestDelete,
  cancelDelete,
  confirmDelete,
})
</script>

<template>
  <section class="knowledge-card files-card" data-testid="knowledge-files-card">
    <div class="files-head">
      <div class="files-head-text">
        <div class="files-title">知识资料</div>
        <div class="files-desc">
          文件名、所属库、类型、大小与索引状态；支持 txt / md / markdown / pdf，
          重复内容不会产生重复版本。
        </div>
        <div
          v-if="isSingleLibraryMode"
          class="files-meta"
          data-testid="knowledge-files-owner"
        >
          <span>上传到：{{ libraryLabel(fixedLibraryId) }}</span>
          <span class="files-meta-dot">·</span>
          <span class="files-owner-hint">文件会直接进入这个库；想传到别的库，先在左侧选中那个库</span>
        </div>
        <div
          v-if="loaded && !listError"
          class="files-meta"
          data-testid="knowledge-files-summary"
        >
          <span data-testid="knowledge-files-total">共 {{ totalCount }} 件资料</span>
          <template v-if="totalBytes !== null">
            <span class="files-meta-dot">·</span>
            <span data-testid="knowledge-files-bytes">占用 {{ formatSize(totalBytes) }}</span>
          </template>
        </div>
      </div>
      <div class="files-actions">
        <label v-if="!isSingleLibraryMode && selectableLibraries.length" class="files-pick">
          筛选
          <select
            v-model="listLibrary"
            data-testid="knowledge-list-library-filter"
            aria-label="按知识库筛选资料"
          >
            <option value="">全部库</option>
            <option
              v-for="lib in selectableLibraries"
              :key="lib.library_id"
              :value="lib.library_id"
            >
              {{ lib.name }}
            </option>
          </select>
        </label>
        <span v-else-if="!isSingleLibraryMode && !librariesReady" class="files-filter-note" data-testid="files-filter-unavailable">
          库清单不可用，暂不能按库筛选
        </span>
        <label v-if="!isSingleLibraryMode && selectableLibraries.length" class="files-pick">
          归属
          <select
            v-model="selectedLibrary"
            data-testid="knowledge-library-select"
            aria-label="上传资料归属知识库"
          >
            <option
              v-for="lib in selectableLibraries"
              :key="lib.library_id"
              :value="lib.library_id"
            >
              {{ lib.name }}
            </option>
          </select>
        </label>
        <label class="btn-sm files-upload" :class="{ disabled: uploadDisabled }">
          {{ uploading ? '上传中…' : '上传资料' }}
          <input
            type="file"
            :accept="ACCEPT"
            :disabled="uploadDisabled"
            data-testid="knowledge-file-input"
            @change="onFileChange"
          />
        </label>
      </div>
    </div>

    <ErrorBanner :message="actionError" />
    <div v-if="deleteNotice" class="files-notice" data-testid="knowledge-delete-notice">
      {{ deleteNotice }}
    </div>

    <div v-if="listError" class="files-failure" data-testid="knowledge-files-failure">
      <span>知识资料读取失败：{{ listError }}</span>
      <button type="button" class="btn-sm" data-testid="knowledge-files-retry" @click="reload">
        重试
      </button>
    </div>

    <div
      v-else-if="loading && !loaded"
      class="placeholder-hint"
      data-testid="knowledge-files-loading"
    >
      知识资料加载中…
    </div>
    <div
      v-else-if="isFilterEmpty"
      class="files-filter-empty"
      data-testid="knowledge-files-filter-empty"
    >
      这个库里还没有资料。
      <button type="button" class="btn-sm" @click="clearFilter">看全部库</button>
    </div>
    <div v-else-if="isEmpty" class="empty-state" data-testid="knowledge-files-empty">
      {{ isSingleLibraryMode
        ? '这个库里还没有资料——点上方「上传资料」把 txt、md 或 pdf 传进这个库。'
        : '还没有知识资料——上传 txt、md 或 pdf 后会在这里看到文件、所属库与索引状态。' }}
    </div>

    <template v-else>
      <div v-if="failedCount" class="files-partial" data-testid="knowledge-files-partial">
        有 {{ failedCount }} 件资料处理失败，已在状态列标出；失败原因见行内提示。
      </div>
      <div class="files-table-wrap">
        <table class="files-table" data-testid="knowledge-files-table">
          <thead>
            <tr>
              <th class="col-name">文件名</th>
              <th v-if="!isSingleLibraryMode" class="col-lib">所属库</th>
              <th class="col-type">类型</th>
              <th class="col-size">大小</th>
              <th class="col-time">更新时间</th>
              <th class="col-status">索引状态</th>
              <th class="col-act">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="doc in documents" :key="doc.doc_id" :data-doc-id="doc.doc_id">
              <td class="col-name">
                <span class="doc-name" :title="doc.filename">{{ doc.filename }}</span>
                <span v-if="doc.error" class="doc-error" :title="doc.error">{{ doc.error }}</span>
              </td>
              <td v-if="!isSingleLibraryMode" class="col-lib">{{ libraryLabel(doc.library_id) }}</td>
              <td class="col-type">{{ typeLabel(doc) }}</td>
              <td class="col-size">{{ formatSize(doc.size) }}</td>
              <td class="col-time">{{ formatUpdated(doc) }}</td>
              <td class="col-status">
                <span class="badge" :class="statusClass(doc.status)">{{ statusLabel(doc.status) }}</span>
                <span v-if="doc.chunk_count != null" class="chunk-hint">{{ doc.chunk_count }} 段</span>
              </td>
              <td class="col-act">
                <div class="row-actions">
                  <button type="button" class="btn-sm" @click="openSummary(doc.doc_id)">详情</button>
                  <template v-if="pendingDelete === doc.doc_id">
                    <span class="delete-confirm-hint">移入最近删除，保留期内可恢复</span>
                    <button
                      type="button"
                      class="btn-sm"
                      data-testid="knowledge-delete-confirm"
                      :disabled="deleting === doc.doc_id"
                      @click="confirmDelete"
                    >
                      {{ deleting === doc.doc_id ? '移入中…' : '移入最近删除' }}
                    </button>
                    <button type="button" class="btn-sm" @click="cancelDelete">取消</button>
                  </template>
                  <button
                    v-else
                    type="button"
                    class="btn-sm"
                    data-testid="knowledge-delete-request"
                    @click="requestDelete(doc.doc_id)"
                  >
                    删除
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="moreError" class="files-failure" data-testid="knowledge-files-more-failure">
        <span>加载更多失败：{{ moreError }}</span>
        <button type="button" class="btn-sm" @click="loadMore">重试</button>
      </div>
      <div v-if="hasMore" class="files-more" data-testid="knowledge-files-truncated">
        已显示 {{ documents.length }} 条，共 {{ totalCount }} 条
        <button
          type="button"
          class="btn-sm"
          data-testid="knowledge-files-show-more"
          :disabled="loadingMore"
          @click="loadMore"
        >
          {{ loadingMore ? '加载中…' : `加载更多（${PAGE_SIZE} 条/页）` }}
        </button>
      </div>
      <div
        v-if="missingUpdatedAt"
        class="files-foot-note"
        data-testid="files-updated-note"
      >
        <template v-if="allUpdatedAtMissing">
          当前服务端未返回更新时间，列内显示「—」；列表按入库时间倒序。
        </template>
        <template v-else>
          有 {{ missingUpdatedAt }} 件资料没有更新时间（服务端未返回该字段），列内显示「—」；
          列表按入库时间倒序。
        </template>
      </div>
    </template>

    <div v-if="summaryLoading" class="placeholder-hint">摘要加载中…</div>
    <div v-else-if="summaryDoc" class="knowledge-summary" data-testid="knowledge-summary">
      <div class="knowledge-summary-head">
        <span class="text-sm font-semibold">{{ summaryDoc.filename }} 的内容摘要</span>
        <button type="button" class="btn-sm" @click="summaryDoc = null">关闭</button>
      </div>
      <pre class="knowledge-summary-text">{{ summaryDoc.summary || summaryDoc.preview || '（无可用摘要）' }}</pre>
      <div class="text-xs text-slate-500">
        chunk 数量：{{ summaryDoc.chunk_count ?? summaryDoc.chunks?.length ?? 0 }}
      </div>
    </div>
  </section>
</template>

<style scoped>
.files-card {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 12px;
}
.files-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: flex-start;
  margin-bottom: 8px;
}
.files-head-text { min-width: 0; }
.files-title { font-size: 14px; font-weight: 600; color: var(--text-body); }
.files-desc { font-size: 12px; color: var(--text-dim); margin-top: 2px; }
.files-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-dim);
  font-variant-numeric: tabular-nums;
}
.files-meta-dot { color: var(--border-soft); }
.files-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  justify-content: flex-end;
}
.files-pick {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-dim);
}
.files-pick select {
  padding: 4px 6px;
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  background: transparent;
  color: var(--text-main);
  font-size: 12px;
  max-width: 160px;
}
.files-filter-note { font-size: 12px; color: var(--warn); }
.files-upload {
  position: relative;
  overflow: hidden;
  white-space: nowrap;
  cursor: pointer;
}
.files-upload.disabled { opacity: 0.6; }
.files-upload input {
  position: absolute;
  inset: 0;
  opacity: 0;
  cursor: pointer;
}
.files-failure,
.files-filter-empty {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  color: var(--warn);
  padding: 8px 0;
}
.files-partial {
  font-size: 12px;
  color: var(--warn);
  margin-bottom: 6px;
}
.files-table-wrap {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  /* 窄窗兜底：表格有最小宽度，容器可横向滚动；正常宽度下不出现滚动条。 */
  overflow-x: auto;
  overflow-y: hidden;
}
.files-table {
  width: 100%;
  min-width: 560px;
  border-collapse: collapse;
  font-size: 12px;
  table-layout: fixed;
}
.files-table th {
  text-align: left;
  font-weight: 600;
  color: var(--text-dim);
  padding: 7px 10px;
  background: var(--hover-wash);
  border-bottom: 1px solid var(--border-soft);
  white-space: nowrap;
}
.files-table td {
  padding: 7px 10px;
  border-bottom: 1px solid var(--border-soft);
  color: var(--text-main);
  vertical-align: top;
}
.files-table tbody tr:last-child td { border-bottom: none; }
.files-table tbody tr:hover { background: var(--hover-wash); }
.col-name { width: 30%; }
.col-lib { width: 13%; }
.col-type { width: 8%; }
.col-size { width: 9%; }
.col-time { width: 13%; }
.col-status { width: 14%; }
.col-act { width: 13%; }
.doc-name {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
  color: var(--text-body);
}
.doc-error {
  display: block;
  margin-top: 2px;
  font-size: 11px;
  color: var(--warn);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.chunk-hint { margin-left: 6px; font-size: 11px; color: var(--text-dim); }
/* 操作列：窄窗下按钮换行，不撑破表格（此前 white-space:nowrap 会把最右侧裁掉）。 */
.col-act { white-space: normal; }
.row-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.files-more {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 8px;
  font-size: 12px;
  color: var(--text-dim);
}
.files-foot-note {
  margin-top: 6px;
  font-size: 11px;
  color: var(--text-dim);
}
.files-notice {
  font-size: 12px;
  color: var(--success);
  margin-bottom: 6px;
}
.delete-confirm-hint {
  flex-basis: 100%;
  font-size: 11px;
  color: var(--text-dim);
}
.knowledge-summary { margin-top: 12px; border-top: 1px solid var(--border-soft); padding-top: 10px; }
.knowledge-summary-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 6px;
}
.knowledge-summary-text {
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 12px;
  color: var(--text-dim);
  margin: 0 0 6px;
  max-height: 240px;
  overflow: auto;
}
@media (max-width: 1180px) {
  .col-name { width: 26%; }
  .col-time { width: 15%; }
}
/* 940 / 1024 这类窄窗：收紧内边距、给操作列留够宽度，按钮放得下且不裁切。 */
@media (max-width: 1024px) {
  .files-table th,
  .files-table td { padding: 7px 8px; }
  .files-table .btn-sm { padding: 4px 8px; }
  .col-name { width: 24%; }
  .col-lib { width: 13%; }
  .col-type { width: 8%; }
  .col-size { width: 9%; }
  .col-time { width: 14%; }
  .col-status { width: 14%; }
  .col-act { width: 18%; }
}
</style>
