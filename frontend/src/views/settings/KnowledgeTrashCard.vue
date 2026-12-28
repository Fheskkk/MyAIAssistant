<script setup lang="ts">
/**
 * KnowledgeTrashCard —— 「知识库」页的「最近删除」（统一回收站）区域。
 *
 * 覆盖所有用户库的已删资料文件、图库照片与整个自建知识库：
 * - 数据源：`GET /knowledge/trash`（可按 library_id 筛选、键集游标分页）；
 * - 恢复：资料/图库条目走 `POST /knowledge/trash/{doc_id}/restore`，
 *   整库走 `POST /knowledge/libraries/{library_id}/trash/restore`；
 * - 清空：`DELETE /knowledge/trash?confirm=1[&library_id=]` 永久删除原件并释放空间，
 *   界面强制二次确认；
 * - 保留天数与剩余时间由服务端给（`retention_days` / `expires_at` / `days_remaining`）。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { ApiError } from '../../api/client'
import {
  listKnowledgeTrash,
  purgeKnowledgeTrash,
  restoreKnowledgeTrashItem,
  restoreLibraryFromTrash,
} from '../../api/knowledge'
import type { UnifiedTrashItem } from '../../api/knowledge'
import ErrorBanner from '../../components/ErrorBanner.vue'

interface LibraryOption {
  library_id: string
  name: string
}

const props = defineProps<{
  libraries: LibraryOption[]
}>()

const emit = defineEmits<{ changed: [] }>()

const PAGE_SIZE = 50

const items = ref<UnifiedTrashItem[]>([])
const nextCursor = ref<string | null>(null)
const retentionDays = ref<number | null>(null)
/** 空串 = 全部库。 */
const filterLibrary = ref('')
const loading = ref(false)
const loadingMore = ref(false)
const loaded = ref(false)
const errorText = ref('')
const notice = ref('')
const busyKey = ref('')
const confirmPurge = ref(false)
const purging = ref(false)
/** 请求代次：切换筛选/刷新时作废旧响应。 */
let requestSeq = 0

const filterOptions = computed<LibraryOption[]>(() => {
  const map = new Map<string, string>()
  for (const lib of props.libraries) {
    if (lib.library_id === 'diary') continue
    map.set(lib.library_id, lib.name)
  }
  // 已删除的库不在库清单里：从回收站条目里补上它的标识与展示名，仍可按它筛选。
  for (const item of items.value) {
    if (!map.has(item.library_id)) {
      map.set(item.library_id, item.library_name || item.library_id)
    }
  }
  return [...map.entries()].map(([library_id, name]) => ({ library_id, name }))
})

const selectedFilterName = computed(() => {
  if (!filterLibrary.value) return ''
  const found = filterOptions.value.find((item) => item.library_id === filterLibrary.value)
  return found?.name || filterLibrary.value
})

const isEmpty = computed(
  () => loaded.value && !errorText.value && !loading.value && items.value.length === 0)

const retentionText = computed(() => {
  const days = retentionDays.value ?? items.value[0]?.retention_days ?? 30
  return `删掉的资料、图库照片与自建知识库会先进这里，保留 ${days} 天可恢复；到期或清空后永久删除原件并释放空间。`
})

function formatBytes(value: number | null | undefined): string {
  const size = Number(value || 0)
  if (!Number.isFinite(size) || size <= 0) return '0 B'
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  if (size < 1024 * 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`
  return `${(size / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function formatDate(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(String(value))
  if (Number.isNaN(date.getTime())) return '—'
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
    + ` ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function typeLabel(item: UnifiedTrashItem): string {
  if (item.item_type === 'library') return '知识库'
  if (item.item_type === 'gallery') return '图库照片'
  return '资料文件'
}

function itemTitle(item: UnifiedTrashItem): string {
  if (item.item_type === 'library') return item.filename || item.library_name || item.library_id
  return item.filename || item.doc_id || '未命名资料'
}

function daysLeft(item: UnifiedTrashItem): number {
  const value = Number(item.days_remaining)
  return Number.isFinite(value) && value > 0 ? Math.floor(value) : 0
}

function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    const code = String(error.body?.error || '')
    if (code === 'library_name_conflict') {
      return '已有同名知识库，请先给在用的同名库改名后再恢复（数据仍在最近删除里）'
    }
    if (code === 'document_not_found' || code === 'item_not_found') {
      return '这条最近删除记录已不存在（可能已恢复或已到期清理）'
    }
    if (code === 'confirm_required') return '清空最近删除需要显式确认，请重试'
    if (code === 'unavailable') return '知识回收站暂不可用，请确认服务端已升级并可用'
    return error.message
  }
  return error instanceof Error ? error.message : '操作失败，请稍后重试'
}

async function reload(): Promise<void> {
  const seq = ++requestSeq
  loading.value = true
  loadingMore.value = false
  errorText.value = ''
  items.value = []
  nextCursor.value = null
  try {
    const page = await listKnowledgeTrash({
      library_id: filterLibrary.value || null,
      limit: PAGE_SIZE,
    })
    if (seq !== requestSeq) return
    items.value = Array.isArray(page?.items) ? page.items : []
    nextCursor.value = page?.next_cursor ?? null
    retentionDays.value = typeof page?.retention_days === 'number'
      ? page.retention_days : null
    if (Number(page?.purged_expired || 0) > 0) {
      notice.value = `已自动清理 ${page.purged_expired} 条到期条目并释放空间`
    }
  } catch (error) {
    if (seq !== requestSeq) return
    items.value = []
    nextCursor.value = null
    errorText.value = describeError(error)
  } finally {
    if (seq === requestSeq) {
      loading.value = false
      loaded.value = true
    }
  }
}

async function loadMore(): Promise<void> {
  const cursor = nextCursor.value
  if (!cursor || loading.value || loadingMore.value) return
  const seq = requestSeq
  loadingMore.value = true
  errorText.value = ''
  try {
    const page = await listKnowledgeTrash({
      library_id: filterLibrary.value || null,
      limit: PAGE_SIZE,
      cursor,
    })
    if (seq !== requestSeq) return
    const seen = new Set(items.value.map((item) => item.trash_id))
    for (const item of Array.isArray(page?.items) ? page.items : []) {
      if (seen.has(item.trash_id)) continue
      seen.add(item.trash_id)
      items.value.push(item)
    }
    nextCursor.value = page?.next_cursor ?? null
  } catch (error) {
    if (seq !== requestSeq) return
    errorText.value = describeError(error)
  } finally {
    if (seq === requestSeq) loadingMore.value = false
  }
}

function onFilterChange(): void {
  confirmPurge.value = false
  notice.value = ''
  void reload()
}

async function restoreItem(item: UnifiedTrashItem): Promise<void> {
  if (busyKey.value || purging.value) return
  busyKey.value = item.trash_id
  errorText.value = ''
  notice.value = ''
  try {
    if (item.item_type === 'library') {
      const result = await restoreLibraryFromTrash(item.library_id)
      const count = Number(result?.documents_restored || 0)
      notice.value = `已恢复知识库「${item.library_name || itemTitle(item)}」`
        + (count > 0 ? `（${count} 份资料）` : '')
    } else {
      if (!item.doc_id) throw new Error('缺少资料标识')
      await restoreKnowledgeTrashItem(item.doc_id)
      notice.value = `已恢复「${itemTitle(item)}」到「${item.library_name || item.library_id}」`
    }
    items.value = items.value.filter((row) => row.trash_id !== item.trash_id)
    emit('changed')
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    busyKey.value = ''
  }
}

async function purgeAll(): Promise<void> {
  if (!confirmPurge.value) {
    confirmPurge.value = true
    return
  }
  if (purging.value) return
  purging.value = true
  errorText.value = ''
  notice.value = ''
  try {
    const result = await purgeKnowledgeTrash({ library_id: filterLibrary.value || null })
    const docs = Number(result?.documents_removed || 0)
    const libs = Number(result?.libraries_removed || 0)
    notice.value = `已永久删除 ${docs} 份资料`
      + (libs > 0 ? `、${libs} 个知识库` : '')
      + `，释放 ${formatBytes(result?.bytes_freed)}`
    confirmPurge.value = false
    await reload()
    emit('changed')
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    purging.value = false
  }
}

function cancelPurge(): void {
  confirmPurge.value = false
}

watch(filterLibrary, () => {
  confirmPurge.value = false
})

onMounted(() => {
  void reload()
})

defineExpose({ reload, loadMore, restoreItem, purgeAll })
</script>

<template>
  <section class="knowledge-card trash-card" data-testid="knowledge-trash-card">
    <div class="trash-head">
      <div class="trash-head-text">
        <div class="trash-title">最近删除</div>
        <div class="trash-desc" data-testid="trash-retention">{{ retentionText }}</div>
      </div>
      <div class="trash-actions">
        <label class="trash-pick">
          筛选
          <select
            v-model="filterLibrary"
            data-testid="trash-library-filter"
            aria-label="按知识库筛选最近删除"
            @change="onFilterChange"
          >
            <option value="">全部库</option>
            <option
              v-for="lib in filterOptions"
              :key="lib.library_id"
              :value="lib.library_id"
            >
              {{ lib.name }}
            </option>
          </select>
        </label>
        <button
          type="button"
          class="btn-sm trash-purge"
          :class="{ 'is-danger': confirmPurge }"
          :disabled="purging || loading || !items.length"
          data-testid="trash-purge"
          @click="purgeAll"
        >
          {{ purging ? '清空中…' : confirmPurge ? '确认清空（永久删除）' : '清空最近删除' }}
        </button>
        <button
          v-if="confirmPurge"
          type="button"
          class="btn-sm"
          data-testid="trash-purge-cancel"
          :disabled="purging"
          @click="cancelPurge"
        >取消</button>
      </div>
    </div>

    <div v-if="confirmPurge" class="trash-purge-note" data-testid="trash-purge-confirm-note">
      将永久删除{{ filterLibrary ? `「${selectedFilterName}」` : '全部库' }}最近删除里的资料与原件并释放空间，
      不可恢复；确定后再点「确认清空（永久删除）」。
    </div>

    <div v-if="errorText" class="trash-error-row">
      <ErrorBanner :message="errorText" />
      <button
        type="button"
        class="btn-sm"
        data-testid="trash-retry"
        :disabled="loading"
        @click="reload"
      >重试</button>
    </div>
    <div v-if="notice" class="trash-notice" data-testid="trash-notice">{{ notice }}</div>

    <div v-if="loading && !loaded" class="placeholder-hint" data-testid="trash-loading">
      最近删除加载中…
    </div>
    <div v-else-if="isEmpty" class="empty-state" data-testid="trash-empty">
      {{ filterLibrary ? '这个知识库里没有最近删除的条目。' : '最近删除是空的。' }}
    </div>
    <template v-else-if="items.length">
      <div class="trash-list" data-testid="trash-list">
        <article
          v-for="item in items"
          :key="item.trash_id"
          class="trash-row"
          data-testid="trash-item"
          :data-trash-id="item.trash_id"
          :data-item-type="item.item_type"
        >
          <div class="trash-main">
            <div class="trash-name" :title="itemTitle(item)">
              <span class="badge" :class="`badge-${item.item_type}`">{{ typeLabel(item) }}</span>
              <span class="trash-filename">{{ itemTitle(item) }}</span>
            </div>
            <div class="trash-meta">
              <span>{{ item.library_name || item.library_id }}</span>
              <span v-if="item.item_type === 'library' && item.document_count">
                · {{ item.document_count }} 份资料
              </span>
              <span v-else>· {{ formatBytes(item.size) }}</span>
              <span>· 删除于 {{ formatDate(item.deleted_at) }}</span>
              <span>· 到期 {{ formatDate(item.expires_at) }}</span>
            </div>
          </div>
          <div class="trash-side">
            <span class="trash-days" data-testid="trash-days-left">
              {{ daysLeft(item) > 0 ? `还剩 ${daysLeft(item)} 天` : '即将到期' }}
            </span>
            <button
              type="button"
              class="btn-sm"
              data-testid="trash-restore"
              :disabled="busyKey === item.trash_id || purging"
              @click="restoreItem(item)"
            >
              {{ busyKey === item.trash_id
                ? '恢复中…'
                : item.item_type === 'library' ? '恢复整库' : '恢复' }}
            </button>
          </div>
        </article>
      </div>
      <div v-if="nextCursor" class="trash-more">
        已显示 {{ items.length }} 条
        <button
          type="button"
          class="btn-sm"
          data-testid="trash-show-more"
          :disabled="loadingMore"
          @click="loadMore"
        >{{ loadingMore ? '加载中…' : `加载更多（${PAGE_SIZE} 条/页）` }}</button>
      </div>
    </template>
  </section>
</template>

<style scoped>
.trash-card {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 12px;
}
.trash-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: flex-start;
  margin-bottom: 8px;
}
.trash-head-text { min-width: 0; }
.trash-title { font-size: 14px; font-weight: 600; color: var(--text-body); }
.trash-desc { font-size: 12px; color: var(--text-dim); margin-top: 2px; }
.trash-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  justify-content: flex-end;
}
.trash-pick {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-dim);
}
.trash-pick select {
  padding: 4px 6px;
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  background: transparent;
  color: var(--text-main);
  font-size: 12px;
  max-width: 160px;
}
.trash-purge { border-color: var(--warn); color: var(--warn); }
.trash-purge.is-danger { border-color: var(--danger); color: var(--danger); }
.trash-purge-note {
  font-size: 12px;
  color: var(--warn);
  margin-bottom: 8px;
}
.trash-notice {
  font-size: 12px;
  color: var(--success);
  margin-bottom: 8px;
}
.trash-error-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.trash-list {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  overflow: hidden;
}
.trash-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border-soft);
}
.trash-row:last-child { border-bottom: none; }
.trash-main { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
.trash-name {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 12px;
  color: var(--text-body);
}
.trash-filename {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
}
.trash-meta {
  font-size: 11px;
  color: var(--text-dim);
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.trash-side {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}
.trash-days { font-size: 11px; color: var(--text-dim); white-space: nowrap; }
.trash-more {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 8px;
  font-size: 12px;
  color: var(--text-dim);
}
.badge-document { border-color: var(--border-soft); color: var(--text-dim); }
.badge-gallery { border-color: var(--accent); color: var(--accent); }
.badge-library { border-color: var(--accent-warm); color: var(--accent-warm); }
</style>