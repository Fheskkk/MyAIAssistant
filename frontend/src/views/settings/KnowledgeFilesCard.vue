<script setup lang="ts">
/**
 * 知识资料管理卡：上传、真实状态/chunk 数、内容摘要与删除。
 *
 * PG-only 形态下后端始终注册 /knowledge/files；
 * 本组件只消费该 PG 权威面，不做问答检索。列表/详情/删除经 apiRequest，
 * multipart 上传经 fetch（与图片上传同一 authHeaders/currentApiBase 口径）。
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

interface KnowledgeLibrary {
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
}

interface KnowledgeDocumentDetail extends KnowledgeDocument {
  summary?: string | null
  preview?: string | null
  chunks?: { seq: number; text: string }[]
}

interface KnowledgeListBody {
  documents?: KnowledgeDocument[]
}

const ACCEPT = '.txt,.md,.markdown,.pdf'

const documents = ref<KnowledgeDocument[]>([])
const libraries = ref<KnowledgeLibrary[]>([])
const selectedLibrary = ref('default')
/** 列表过滤（空串 = 全部库）。服务端已排除内置日记库，这里只做库内过滤。 */
const listLibrary = ref('')
const loading = ref(false)
const uploading = ref(false)
const errorText = ref('')
const pendingDelete = ref<string | null>(null)
const deleting = ref<string | null>(null)
const summaryDoc = ref<KnowledgeDocumentDetail | null>(null)
const summaryLoading = ref(false)

const isEmpty = computed(() => !loading.value && documents.value.length === 0)

function statusLabel(status: string): string {
  if (status === 'ready') return '已就绪'
  if (status === 'failed') return '处理失败'
  return '处理中'
}

function statusClass(status: string): string {
  if (status === 'ready') return 'badge-accent'
  if (status === 'failed') return 'badge-warn'
  return 'badge-purple'
}

function formatSize(size: number | null | undefined): string {
  if (size == null) return ''
  if (size < 1024) return `${size} B`
  return `${(size / 1024).toFixed(1)} KB`
}

function libraryLabel(libraryId: string | null | undefined): string {
  const key = String(libraryId || 'default')
  return libraries.value.find((item) => item.library_id === key)?.name || key
}

async function reloadLibraries(): Promise<void> {
  try {
    const body = await apiRequest<{ libraries?: KnowledgeLibrary[] }>(
      'GET', 'knowledge/libraries')
    libraries.value = Array.isArray(body?.libraries) ? body.libraries : []
    if (
      libraries.value.length
      && !libraries.value.some((item) => item.library_id === selectedLibrary.value)
    ) {
      selectedLibrary.value = libraries.value[0]?.library_id || 'default'
    }
    if (
      listLibrary.value
      && !libraries.value.some((item) => item.library_id === listLibrary.value)
    ) {
      listLibrary.value = ''
    }
  } catch {
    libraries.value = []
    selectedLibrary.value = 'default'
  }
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
  try {
    const path = listLibrary.value
      ? `knowledge/files?library_id=${encodeURIComponent(listLibrary.value)}`
      : 'knowledge/files'
    const body = await apiRequest<KnowledgeListBody>('GET', path)
    documents.value = Array.isArray(body?.documents) ? body.documents : []
  } catch (e) {
    documents.value = []
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

watch(listLibrary, () => {
  void reload()
})

/** 上传单文件；失败原因原样展示，成功/失败后均重读真实列表。 */
async function upload(file: File): Promise<void> {
  if (uploading.value) return
  const epoch = connectionEpoch.value
  uploading.value = true
  errorText.value = ''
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
      errorText.value = detail || `上传失败（HTTP ${response.status}）`
      await reload()
      return
    }
    const body = (await response.json()) as {
      status?: string
      error?: string
    }
    if (body?.status === 'failed') {
      errorText.value = body.error || '文档处理失败'
    }
    await reload()
  } catch {
    errorText.value = '上传失败：网络错误，请确认服务可达后重试'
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
  errorText.value = ''
  try {
    summaryDoc.value = await apiRequest<KnowledgeDocumentDetail>(
      'GET',
      `knowledge/files/${docId}`,
    )
  } catch (e) {
    summaryDoc.value = null
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    summaryLoading.value = false
  }
}

function requestDelete(docId: string): void {
  pendingDelete.value = docId
  errorText.value = ''
}

function cancelDelete(): void {
  pendingDelete.value = null
}

async function confirmDelete(): Promise<void> {
  const docId = pendingDelete.value
  if (!docId) return
  deleting.value = docId
  errorText.value = ''
  try {
    await apiRequest<{ status?: string }>('DELETE', `knowledge/files/${docId}`)
    pendingDelete.value = null
    if (summaryDoc.value?.doc_id === docId) summaryDoc.value = null
    await reload()
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    deleting.value = null
  }
}

onMounted(() => {
  void reload()
  void reloadLibraries()
})

defineExpose({
  reload,
  upload,
  onFileChange,
  openSummary,
  requestDelete,
  cancelDelete,
  confirmDelete,
})
</script>

<template>
  <section class="knowledge-card" data-testid="knowledge-files-card">
    <div class="knowledge-head">
      <div>
        <div class="text-sm font-semibold text-slate-200">知识资料</div>
        <div class="text-xs text-slate-500">
          支持 txt / md / markdown / pdf；原件存本地资产目录，提取文本与 chunk 存 PostgreSQL。
          重复内容不会产生重复版本。
        </div>
      </div>
      <div class="knowledge-upload-actions">
        <label v-if="libraries.length" class="knowledge-library-pick">
          查看
          <select
            v-model="listLibrary"
            data-testid="knowledge-list-library-filter"
            aria-label="按知识库过滤资料列表"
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
        <label v-if="libraries.length" class="knowledge-library-pick">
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
        <label class="btn-sm knowledge-upload" :class="{ disabled: uploading }">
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

    <ErrorBanner :message="errorText" />

    <div v-if="loading && documents.length === 0" class="placeholder-hint">知识资料加载中…</div>
    <div v-else-if="isEmpty" class="empty-state">
      暂无知识资料——上传 txt、md 或 pdf 后会在此显示真实处理状态与 chunk 数量。
    </div>

    <div v-else class="knowledge-list">
      <div
        v-for="doc in documents"
        :key="doc.doc_id"
        class="knowledge-row"
        :data-doc-id="doc.doc_id"
      >
        <div class="knowledge-row-main">
          <div class="knowledge-name">
            <span class="font-mono">{{ doc.filename }}</span>
            <span class="badge" :class="statusClass(doc.status)">{{ statusLabel(doc.status) }}</span>
          </div>
          <div class="knowledge-meta">
            <span>库：{{ libraryLabel(doc.library_id) }}</span>
            <span>chunk：{{ doc.chunk_count ?? 0 }}</span>
            <span v-if="doc.size != null">大小：{{ formatSize(doc.size) }}</span>
            <span v-if="doc.ext">类型：.{{ doc.ext }}</span>
          </div>
          <div v-if="doc.status === 'failed' && doc.error" class="knowledge-error">
            失败原因：{{ doc.error }}
          </div>
        </div>

        <div class="knowledge-actions">
          <button type="button" class="btn-sm" @click="openSummary(doc.doc_id)">查看摘要</button>
          <template v-if="pendingDelete === doc.doc_id">
            <span class="knowledge-confirm">确认删除「{{ doc.filename }}」？</span>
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
      </div>
    </div>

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
.knowledge-card {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 12px;
}
.knowledge-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: flex-start;
  margin-bottom: 10px;
}
.knowledge-upload-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  justify-content: flex-end;
}
.knowledge-library-pick {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-dim);
}
.knowledge-library-pick select {
  padding: 4px 6px;
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  background: transparent;
  color: var(--text-main);
  font-size: 12px;
  max-width: 160px;
}
.knowledge-upload {
  position: relative;
  overflow: hidden;
  white-space: nowrap;
  cursor: pointer;
}
.knowledge-upload.disabled {
  opacity: 0.6;
}
.knowledge-upload input {
  position: absolute;
  inset: 0;
  opacity: 0;
  cursor: pointer;
}
.knowledge-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.knowledge-row {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 10px;
  display: flex;
  gap: 10px;
  justify-content: space-between;
  align-items: flex-start;
}
.knowledge-row-main {
  min-width: 0;
  flex: 1;
}
.knowledge-name {
  display: flex;
  align-items: center;
  gap: 8px;
  word-break: break-all;
}
.knowledge-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-dim);
}
.knowledge-error {
  margin-top: 4px;
  font-size: 12px;
  color: var(--warn);
}
.knowledge-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  justify-content: flex-end;
}
.knowledge-confirm {
  font-size: 12px;
  color: var(--warn);
}
.knowledge-summary {
  margin-top: 12px;
  border-top: 1px solid var(--border-soft);
  padding-top: 10px;
}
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
</style>
