<script setup lang="ts">
/**
 * MemoryView（memory）——记忆页：数字卡 + 资料表格 + 状态。
 *
 * 数据全部来自既有接口，不造数据、不用 0 冒充缺失：
 * - `GET /recall/status` → `conversation_index`（对话原文：条数 / 切块 / 向量）；
 * - `GET /knowledge/libraries?include=index` → 逐库索引计数（文档 / 片段 / 向量 /
 *   待补 / 失败），页面按「不含日记与图库」的口径汇总；
 * - `GET /knowledge/files?limit=1` → 知识资料原件占用（读过滤后全量 `total_bytes`，
 *   不遍历 documents 累加）；不传 `library_id`，服务端默认已排除日记与图库，
 *   页面不做本地过滤；资料列表本身在 KnowledgeFilesTable 里分页加载；
 * - `GET /knowledge/libraries/gallery/storage` → 图库占用（在架 + 最近删除）。
 *
 * 任一来源失败或字段缺席 = 对应数字卡显示「状态不可用」，并给出可重试的说明；
 * 只有一部分失败时其余部分照常显示（部分失败态）。
 *
 * 保留入口：图库、日记（路由链到既有页面，不在这里重做一套）、最近删除（回收站）、
 * 知识库管理卡、知识库 AI 访问授权卡。
 */
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { apiRequest } from '../api/client'
import { listKnowledgeFiles } from '../api/knowledge'
import KnowledgeFilesTable from './settings/KnowledgeFilesTable.vue'
import KnowledgeLibrariesCard from './settings/KnowledgeLibrariesCard.vue'
import KnowledgeLibraryAccessCard from './settings/KnowledgeLibraryAccessCard.vue'
import KnowledgeTrashCard from './settings/KnowledgeTrashCard.vue'

type SourceState = 'loading' | 'ready' | 'unavailable'

interface ConversationIndexStatus {
  messages?: number
  chunks?: number
  vectors?: number
  missing_vectors?: number
  rejected_vectors?: number
  pending_messages?: boolean
}

interface LibraryIndexStatus {
  state?: string
  documents?: number
  failed_documents?: number
  chunks?: number
  vectors?: number
  missing_vectors?: number
}

interface LibraryRow {
  library_id: string
  name: string
  type?: string
  builtin?: string | null
  status?: string
  index?: LibraryIndexStatus
}

interface GalleryStorageBody {
  items?: number
  bytes?: number
  trash_items?: number
  trash_bytes?: number
}

/** 内置库标识：数字卡口径与资料表一致，都不含这两个库。 */
const EXCLUDED_LIBRARIES = ['diary', 'gallery']
const GALLERY_LIBRARY_ID = 'gallery'
const UNAVAILABLE = '状态不可用'

const sources = ref<Record<'recall' | 'libraries' | 'files' | 'gallery', SourceState>>({
  recall: 'loading',
  libraries: 'loading',
  files: 'loading',
  gallery: 'loading',
})
const conversationIndex = ref<ConversationIndexStatus | null>(null)
const libraries = ref<LibraryRow[]>([])
/** 知识资料原件占用（服务端过滤后全量的 `total_bytes`）。 */
const knowledgeTotalBytes = ref<number | null>(null)
const galleryStorage = ref<GalleryStorageBody | null>(null)
const refreshing = ref(false)
const loadedOnce = ref(false)
/** 资料表句柄：重建索引后让它回到第一页重新加载。 */
const filesTable = ref<{ reload: () => Promise<void> } | null>(null)
/** 最近删除卡片句柄：资料/库删除或恢复后让它刷新。 */
const trashCard = ref<{ reload: () => Promise<void> } | null>(null)
/** 知识库管理卡与 AI 访问授权卡句柄：从最近删除恢复整库后同步刷新。 */
const librariesCard = ref<{ reload: () => Promise<void> } | null>(null)
const accessCard = ref<{ reload: () => Promise<void> } | null>(null)

function numeric(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function formatNumber(value: number | null): string {
  if (value === null) return UNAVAILABLE
  return value.toLocaleString('zh-CN')
}

function formatBytes(value: number | null): string {
  if (value === null) return UNAVAILABLE
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`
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

async function loadFiles(): Promise<void> {
  try {
    // 只要全量口径：limit=1 拿 `total_bytes`，不再把 documents 全量拉回来累加。
    // 不传 library_id = 服务端默认排除日记与图库；本页不做本地过滤。
    const body = await listKnowledgeFiles({ limit: 1 })
    knowledgeTotalBytes.value = numeric(body?.total_bytes)
    sources.value.files = knowledgeTotalBytes.value === null ? 'unavailable' : 'ready'
  } catch {
    knowledgeTotalBytes.value = null
    sources.value.files = 'unavailable'
  }
}

async function loadGalleryStorage(): Promise<void> {
  try {
    const body = await apiRequest<GalleryStorageBody>(
      'GET', `knowledge/libraries/${GALLERY_LIBRARY_ID}/storage`)
    galleryStorage.value = body && typeof body === 'object' ? body : null
    sources.value.gallery = galleryStorage.value ? 'ready' : 'unavailable'
  } catch {
    galleryStorage.value = null
    sources.value.gallery = 'unavailable'
  }
}

/** 刷新全部来源：各来源独立降级，一个失败不影响其余（部分失败态）。 */
async function refresh(): Promise<void> {
  if (refreshing.value) return
  refreshing.value = true
  sources.value = { recall: 'loading', libraries: 'loading', files: 'loading', gallery: 'loading' }
  await Promise.all([loadRecall(), loadLibraries(), loadFiles(), loadGalleryStorage()])
  refreshing.value = false
  loadedOnce.value = true
}

const initialLoading = computed(() => refreshing.value && !loadedOnce.value)

/** 知识库卡片重建索引/删库后：资料表回到第一页、最近删除、授权卡与数字卡一起刷新。 */
function onLibrariesChanged(): void {
  void filesTable.value?.reload()
  void trashCard.value?.reload()
  void accessCard.value?.reload()
  void refresh()
}

/** 资料表删除/上传后：数字卡与最近删除一起刷新。 */
function onFilesChanged(): void {
  void trashCard.value?.reload()
  void refresh()
}

/** 最近删除恢复/清空后：资料表、知识库管理卡、AI 授权卡与数字卡全部刷新。 */
function onTrashChanged(): void {
  void filesTable.value?.reload()
  void librariesCard.value?.reload()
  void accessCard.value?.reload()
  void refresh()
}

/** 手动刷新：数字卡、资料表、最近删除、知识库管理与授权卡全部重新读取。 */
function refreshAll(): void {
  void filesTable.value?.reload()
  void trashCard.value?.reload()
  void librariesCard.value?.reload()
  void accessCard.value?.reload()
  void refresh()
}

const failedSources = computed(() => {
  const names: string[] = []
  if (sources.value.recall === 'unavailable') names.push('对话原文索引')
  if (sources.value.libraries === 'unavailable') names.push('知识库统计')
  if (sources.value.files === 'unavailable') names.push('知识资料占用')
  if (sources.value.gallery === 'unavailable') names.push('图库占用')
  return names
})
const allFailed = computed(() => failedSources.value.length === 4)
const partialFailed = computed(() =>
  failedSources.value.length > 0 && failedSources.value.length < 4)

// ---------------------------------------------------------------- 数字卡口径

const conversationMessages = computed(() =>
  sources.value.recall === 'ready' ? numeric(conversationIndex.value?.messages) : null)
const conversationChunks = computed(() =>
  sources.value.recall === 'ready' ? numeric(conversationIndex.value?.chunks) : null)
const conversationVectors = computed(() =>
  sources.value.recall === 'ready' ? numeric(conversationIndex.value?.vectors) : null)
const conversationPending = computed(() =>
  Boolean(conversationIndex.value?.pending_messages))

/** 知识库清单里可用于资料/数字的库（排除日记与图库）。 */
const tableLibraries = computed(() =>
  libraries.value.filter(
    (lib) => !EXCLUDED_LIBRARIES.includes(String(lib.library_id))))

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

const knowledgeBytes = computed<number | null>(() =>
  // 服务端 `total_bytes` 已是「排除日记与图库」后的全量口径，直接用，不再本地累加。
  sources.value.files === 'ready' ? knowledgeTotalBytes.value : null)

const galleryBytes = computed<number | null>(() => {
  if (sources.value.gallery !== 'ready') return null
  const onShelf = numeric(galleryStorage.value?.bytes)
  const trash = numeric(galleryStorage.value?.trash_bytes)
  if (onShelf === null && trash === null) return null
  return (onShelf ?? 0) + (trash ?? 0)
})

const totalBytes = computed<number | null>(() => {
  const values = [knowledgeBytes.value, galleryBytes.value]
    .filter((value): value is number => value !== null)
  if (!values.length) return null
  return values.reduce((sum, value) => sum + value, 0)
})

const storageDetail = computed(() => {
  const knowledge = knowledgeBytes.value === null
    ? '知识资料不可用'
    : `知识资料 ${formatBytes(knowledgeBytes.value)}`
  const gallery = galleryBytes.value === null
    ? '图库不可用'
    : `图库 ${formatBytes(galleryBytes.value)}（含最近删除）`
  return `${knowledge} · ${gallery}`
})

onMounted(() => {
  void refresh()
})
</script>

<template>
  <div class="memory-page">
    <div class="page-header memory-head">
      <div>
        <div class="page-title">记忆</div>
        <div class="page-desc">
          对话原文与知识资料的真实状态；数字来自服务端，接口不可用时显示「状态不可用」。
        </div>
      </div>
      <button
        type="button"
        class="btn-sm"
        data-testid="memory-refresh"
        :disabled="refreshing"
        @click="refreshAll"
      >
        {{ refreshing ? '刷新中…' : '刷新' }}
      </button>
    </div>

    <div class="px-6 py-4 flex flex-col gap-4">
      <section class="memory-overview" data-testid="memory-overview" aria-label="记忆概览">
        <div v-if="initialLoading" class="placeholder-hint memory-loading" data-testid="memory-loading">
          正在读取记忆状态…
        </div>
        <template v-else>
          <article class="stat-card" data-testid="stat-messages">
            <div class="stat-label">对话原文</div>
            <div
              v-if="conversationMessages === null"
              class="stat-unavailable"
              data-testid="conversation-index-unavailable"
            >
              {{ UNAVAILABLE }}
            </div>
            <div v-else class="stat-value" data-testid="conversation-index-stats">
              {{ formatNumber(conversationMessages) }}<span class="stat-unit">条</span>
            </div>
            <div class="stat-sub">
              <template v-if="conversationMessages !== null">
                切块 {{ formatNumber(conversationChunks) }} 段 · 向量
                {{ formatNumber(conversationVectors) }} 个
              </template>
              <template v-else>GET /recall/status 未返回 conversation_index</template>
            </div>
            <div v-if="conversationPending" class="stat-flag">有新消息待处理</div>
          </article>

          <article class="stat-card" data-testid="stat-documents">
            <div class="stat-label">知识文档（已入库）</div>
            <div v-if="!aggregate" class="stat-unavailable">{{ UNAVAILABLE }}</div>
            <div v-else class="stat-value">
              {{ formatNumber(aggregate.documents) }}<span class="stat-unit">件</span>
            </div>
            <div class="stat-sub">只统计已就绪的资料（失败的不计入）；不含日记与图库</div>
          </article>

          <article class="stat-card" data-testid="stat-chunks">
            <div class="stat-label">片段 / 向量</div>
            <div v-if="!aggregate" class="stat-unavailable">{{ UNAVAILABLE }}</div>
            <div v-else class="stat-pairs">
              <div class="stat-pair">
                <span class="stat-number">{{ formatNumber(aggregate.chunks) }}</span>
                <span class="stat-unit">段</span>
              </div>
              <div class="stat-pair">
                <span class="stat-number">{{ formatNumber(aggregate.vectors) }}</span>
                <span class="stat-unit">个向量</span>
              </div>
            </div>
            <div class="stat-sub">已切块 / 已生成向量</div>
          </article>

          <article class="stat-card" data-testid="stat-pending">
            <div class="stat-label">待补 / 失败</div>
            <div v-if="!aggregate" class="stat-unavailable">{{ UNAVAILABLE }}</div>
            <div v-else class="stat-pairs">
              <div class="stat-pair">
                <span class="stat-number" :class="{ warn: aggregate.missing > 0 }">
                  {{ formatNumber(aggregate.missing) }}
                </span>
                <span class="stat-unit">待补</span>
              </div>
              <div class="stat-pair">
                <span class="stat-number" :class="{ warn: aggregate.failed > 0 }">
                  {{ formatNumber(aggregate.failed) }}
                </span>
                <span class="stat-unit">失败</span>
              </div>
            </div>
            <div class="stat-sub">缺少向量的片段 / 处理失败的资料</div>
          </article>

          <article class="stat-card" data-testid="stat-storage">
            <div class="stat-label">存储占用</div>
            <div v-if="totalBytes === null" class="stat-unavailable">{{ UNAVAILABLE }}</div>
            <div v-else class="stat-value" data-testid="stat-storage-value">
              {{ formatBytes(totalBytes) }}
            </div>
            <div class="stat-sub">{{ storageDetail }}</div>
          </article>
        </template>
      </section>

      <div
        v-if="partialFailed"
        class="memory-banner warn"
        data-testid="memory-partial-failure"
      >
        <span>部分数据暂时不可用：{{ failedSources.join('、') }}，对应数字已按「状态不可用」显示。</span>
        <button type="button" class="btn-sm" :disabled="refreshing" @click="refresh">重试</button>
      </div>
      <div
        v-else-if="allFailed"
        class="memory-banner warn"
        data-testid="memory-load-failure"
      >
        <span>记忆状态读取失败：请确认后端可达后重试（不会用 0 冒充数据）。</span>
        <button type="button" class="btn-sm" :disabled="refreshing" @click="refresh">重试</button>
      </div>

      <div class="memory-note">
        对话原文按时间线收录用户与 AI 的正文（含图片描述、语音转写），系统兜底回复、工具调用与运行状态不入库；
        本页不提供原文搜索。
      </div>

      <div class="memory-entries">
        <RouterLink to="/gallery" class="entry-card" data-testid="gallery-entry">
          <span class="entry-title">图库</span>
          <span class="entry-desc">收藏与导入的图片单独管理，不混进资料表</span>
          <span class="entry-go">进入图库 →</span>
        </RouterLink>
        <RouterLink to="/diary" class="entry-card" data-testid="diary-entry">
          <span class="entry-title">日记</span>
          <span class="entry-desc">每天写下的内容单独成库，只在日记页维护</span>
          <span class="entry-go">进入日记 →</span>
        </RouterLink>
      </div>

      <KnowledgeFilesTable
        ref="filesTable"
        :libraries="tableLibraries"
        :libraries-ready="sources.libraries === 'ready'"
        @changed="onFilesChanged"
      />

      <KnowledgeLibrariesCard ref="librariesCard" @changed="onLibrariesChanged" />

      <KnowledgeTrashCard
        ref="trashCard"
        :libraries="libraries"
        @changed="onTrashChanged"
      />

      <KnowledgeLibraryAccessCard ref="accessCard" />
    </div>
  </div>
</template>

<style scoped>
.memory-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}
.memory-overview {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
}
.memory-loading { grid-column: 1 / -1; }
.stat-card {
  border: 1px solid var(--card-border);
  border-radius: 10px;
  background: var(--card-bg);
  box-shadow: var(--card-shadow);
  padding: 10px 12px 12px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.stat-card::before {
  content: '';
  display: block;
  height: 2px;
  width: 22px;
  border-radius: 2px;
  background: var(--accent);
  margin-bottom: 6px;
}
.stat-label {
  font-size: 12px;
  color: var(--text-dim);
  letter-spacing: 0.02em;
}
.stat-value {
  font-size: 22px;
  font-weight: 700;
  color: var(--text-body);
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}
.stat-pairs { display: flex; align-items: baseline; gap: 14px; }
.stat-pair { display: flex; align-items: baseline; gap: 3px; }
.stat-number {
  font-size: 20px;
  font-weight: 700;
  color: var(--text-body);
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}
.stat-number.warn { color: var(--warn); }
.stat-unit { font-size: 11px; color: var(--text-dim); }
.stat-sub { font-size: 11px; color: var(--text-dim); line-height: 1.4; }
.stat-unavailable {
  font-size: 15px;
  font-weight: 600;
  color: var(--warn);
  line-height: 1.4;
}
.stat-flag {
  margin-top: 4px;
  align-self: flex-start;
  font-size: 11px;
  color: var(--accent);
}
.memory-banner {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  border-radius: 8px;
  padding: 8px 10px;
  border: 1px solid var(--chip-warn-border);
  background: var(--chip-warn-bg);
  color: var(--warn);
}
.memory-note { font-size: 12px; color: var(--text-dim); }
.memory-entries {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
.entry-card {
  border: 1px solid var(--card-border);
  border-radius: 8px;
  background: var(--card-bg);
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  text-decoration: none;
  transition: border-color var(--dur-fast), background var(--dur-fast);
}
.entry-card:hover { border-color: var(--card-hover-border); background: var(--hover-wash); }
.entry-title { font-size: 13px; font-weight: 600; color: var(--text-body); }
.entry-desc { font-size: 12px; color: var(--text-dim); }
.entry-go { font-size: 12px; color: var(--accent); margin-top: 2px; }
@media (max-width: 1280px) {
  .memory-overview { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 900px) {
  .memory-overview { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .memory-entries { grid-template-columns: minmax(0, 1fr); }
}
</style>
