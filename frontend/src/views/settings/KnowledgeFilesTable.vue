<script setup lang="ts">
/**
 * KnowledgeFilesTable —— 记忆页的「知识资料」表格。
 *
 * 列：文件名 / 所属库 / 类型 / 大小 / 更新时间 / 索引状态；支持按库筛选。
 * 数据源只有既有接口：`GET /knowledge/files`（服务端已排除内置日记库与图库
 * 条目），上传 `POST /knowledge/files`，详情/删除 `GET|DELETE /knowledge/files/{id}`。
 * 筛选与「显示前 N 条」都在本地做（个人库规模有限，不再发分页请求）。
 *
 * 更新时间：`Document` 目前不带 `updated_at`（服务端只有入库时间），本列按
 * 「不可用」降级显示「—」，不拿 `created_at` 冒充；字段补上后自动显示。
 */
import { computed, onMounted, ref, watch } from 'vue'
import {
  apiRequest,
  authHeaders,
  currentApiBase,
  joinUrl,
  noteUnauthorized,
} from '../../api/client'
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

interface KnowledgeListBody {
  documents?: KnowledgeDocument[]
}

const props = defineProps<{
  /** 可归属/可筛选的库（父级已排除日记与图库；空 = 库清单不可用）。 */
  libraries: LibraryOption[]
  /** 库清单是否真的读到了（false = 按库筛选与上传归属降级）。 */
  librariesReady: boolean
}>()

const emit = defineEmits<{ changed: [] }>()

const ACCEPT = '.txt,.md,.markdown,.pdf'
/** 一次展示上限：超过只显示前 N 条，并明确写出总数（不假装全都能看到）。 */
const PAGE_SIZE = 50

const documents = ref<KnowledgeDocument[]>([])
/** 空串 = 全部库。 */
const listLibrary = ref('')
const selectedLibrary = ref('')
const loading = ref(false)
const loaded = ref(false)
const listError = ref('')
const uploading = ref(false)
const actionError = ref('')
const pendingDelete = ref<string | null>(null)
const deleting = ref<string | null>(null)
const summaryDoc = ref<KnowledgeDocumentDetail | null>(null)
const summaryLoading = ref(false)
const visibleCount = ref(PAGE_SIZE)

const libraryNames = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  for (const lib of props.libraries) map[lib.library_id] = lib.name
  return map
})

/** 防御性过滤：日记与图库条目永远不进普通资料表（服务端已过滤，这里双保险）。 */
const visibleDocuments = computed(() =>
  documents.value.filter((doc) => {
    const key = String(doc.library_id || 'default')
    if (key === 'diary' || key === 'gallery') return false
    if (listLibrary.value && key !== listLibrary.value) return false
    return true
  }))

const shownDocuments = computed(() => visibleDocuments.value.slice(0, visibleCount.value))
const failedCount = computed(
  () => visibleDocuments.value.filter((doc) => doc.status === 'failed').length)
const truncated = computed(() => visibleDocuments.value.length > shownDocuments.value.length)
/** 更新时间缺失只可能来自旧服务端：只有真的有「—」时才提示，不写死一句旧文案。 */
const missingUpdatedAt = computed(() =>
  visibleDocuments.value.filter((doc) => !doc.updated_at).length)
const allUpdatedAtMissing = computed(() =>
  visibleDocuments.value.length > 0 && missingUpdatedAt.value === visibleDocuments.value.length)

const isEmpty = computed(
  () => loaded.value && !listError.value && documents.value.length === 0)
const isFilterEmpty = computed(() =>
  loaded.value && !listError.value && documents.value.length > 0
  && visibleDocuments.value.length === 0)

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
  const key = String(libraryId || 'default')
  return libraryNames.value[key] || key
}

async function readErrorDetail(response: Response): Promise<string> {
  try {
    const data = (await response.json()) as { error?: unknown; detail?: unknown }
    for (const value of [data?.error, data?.detail]) {
      if (typeof value === 'string' && value) return value
    }
  } catch {
    /* 非 JSON 错误体：回落状态码文案 */
  }
  return ''
}

async function reload(): Promise<void> {
  loading.value = true
  listError.value = ''
  try {
    // 一次取全量：服务端已排除日记与图库；筛选与截断在本地做。
    const body = await apiRequest<KnowledgeListBody>('GET', 'knowledge/files')
    documents.value = Array.isArray(body?.documents) ? body.documents : []
    loaded.value = true
  } catch (e) {
    documents.value = []
    listError.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

/** 上传单文件：归属库来自父级传入的库清单；结束后重读真实列表与统计。 */
async function upload(file: File): Promise<void> {
  if (uploading.value) return
  const epoch = connectionEpoch.value
  uploading.value = true
  actionError.value = ''
  try {
    const form = new FormData()
    form.append('file', file, file.name)
    if (selectedLibrary.value) form.append('library_id', selectedLibrary.value)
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

function onLibraryChange(): void {
  visibleCount.value = PAGE_SIZE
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
}

function cancelDelete(): void {
  pendingDelete.value = null
}

async function confirmDelete(): Promise<void> {
  const docId = pendingDelete.value
  if (!docId) return
  deleting.value = docId
  actionError.value = ''
  try {
    await apiRequest<{ status?: string }>('DELETE', `knowledge/files/${docId}`)
    pendingDelete.value = null
    if (summaryDoc.value?.doc_id === docId) summaryDoc.value = null
    await reload()
    emit('changed')
  } catch (e) {
    actionError.value = e instanceof Error ? e.message : String(e)
  } finally {
    deleting.value = null
  }
}

function showMore(): void {
  visibleCount.value += PAGE_SIZE
}

function clearFilter(): void {
  listLibrary.value = ''
  visibleCount.value = PAGE_SIZE
}

/** 库清单到位/变化后保证「归属」指向一个真实存在的库。 */
function setSelectedFromLibraries(list: LibraryOption[]): void {
  if (!list.length) return
  if (list.some((item) => item.library_id === selectedLibrary.value)) return
  selectedLibrary.value = list[0]?.library_id || ''
}

watch(listLibrary, onLibraryChange)
watch(() => props.libraries, (list) => setSelectedFromLibraries(list))

onMounted(() => {
  void reload()
  setSelectedFromLibraries(props.libraries)
})

defineExpose({
  reload,
  upload,
  onFileChange,
  openSummary,
  requestDelete,
  cancelDelete,
  confirmDelete,
  showMore,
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
      </div>
      <div class="files-actions">
        <label v-if="libraries.length" class="files-pick">
          筛选
          <select
            v-model="listLibrary"
            data-testid="knowledge-list-library-filter"
            aria-label="按知识库筛选资料"
          >
            <option value="">全部库</option>
            <option
              v-for="lib in libraries"
              :key="lib.library_id"
              :value="lib.library_id"
            >
              {{ lib.name }}
            </option>
          </select>
        </label>
        <span v-else-if="!librariesReady" class="files-filter-note" data-testid="files-filter-unavailable">
          库清单不可用，暂不能按库筛选
        </span>
        <label v-if="libraries.length" class="files-pick">
          归属
          <select
            v-model="selectedLibrary"
            data-testid="knowledge-library-select"
            aria-label="上传资料归属知识库"
          >
            <option
              v-for="lib in libraries"
              :key="lib.library_id"
              :value="lib.library_id"
            >
              {{ lib.name }}
            </option>
          </select>
        </label>
        <label class="btn-sm files-upload" :class="{ disabled: uploading }">
          {{ uploading ? '上传中…' : '上传资料' }}
          <input
            type="file"
            :accept="ACCEPT"
            :disabled="uploading"
            data-testid="knowledge-file-input"
            @change="onFileChange"
          />
        </label>
      </div>
    </div>

    <ErrorBanner :message="actionError" />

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
    <div v-else-if="isEmpty" class="empty-state" data-testid="knowledge-files-empty">
      还没有知识资料——上传 txt、md 或 pdf 后会在这里看到文件、所属库与索引状态。
    </div>
    <div
      v-else-if="isFilterEmpty"
      class="files-filter-empty"
      data-testid="knowledge-files-filter-empty"
    >
      这个库里还没有资料。
      <button type="button" class="btn-sm" @click="clearFilter">看全部库</button>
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
              <th class="col-lib">所属库</th>
              <th class="col-type">类型</th>
              <th class="col-size">大小</th>
              <th class="col-time">更新时间</th>
              <th class="col-status">索引状态</th>
              <th class="col-act">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="doc in shownDocuments" :key="doc.doc_id" :data-doc-id="doc.doc_id">
              <td class="col-name">
                <span class="doc-name" :title="doc.filename">{{ doc.filename }}</span>
                <span v-if="doc.error" class="doc-error" :title="doc.error">{{ doc.error }}</span>
              </td>
              <td class="col-lib">{{ libraryLabel(doc.library_id) }}</td>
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
                    <button
                      type="button"
                      class="btn-sm"
                      data-testid="knowledge-delete-confirm"
                      :disabled="deleting === doc.doc_id"
                      @click="confirmDelete"
                    >
                      {{ deleting === doc.doc_id ? '删除中…' : '确认删除' }}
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
      <div v-if="truncated" class="files-more" data-testid="knowledge-files-truncated">
        显示前 {{ shownDocuments.length }} 条，共 {{ visibleDocuments.length }} 条
        <button type="button" class="btn-sm" data-testid="knowledge-files-show-more" @click="showMore">
          再显示 {{ PAGE_SIZE }} 条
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
