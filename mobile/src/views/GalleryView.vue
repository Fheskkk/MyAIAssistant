<script setup lang="ts">
/**
 * GalleryView ——安卓端图库（A9c）：覆盖在对话页之上的全屏层。
 *
 * 不做底部页签，也不改消息渲染；只负责图库自身：
 * 网格/列表、相册与标签过滤、搜索、批量、导入、最近删除、存储占用、条目详情。
 * 入口在对话页右上角，返回时对话页从未卸载（滚动位置与草稿保留）。
 */
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { App as CapacitorApp } from '@capacitor/app'
import type { PluginListenerHandle } from '@capacitor/core'

import { loadGalleryThumbUrl, loadTrashThumbnailUrl } from '../api/assets'
import type { GalleryItem } from '../api/gallery'
import {
  daysUntil, formatBytes, formatDate, itemLabel, tagNames,
} from '../gallery/format'
import ImportSheet from '../gallery/ImportSheet.vue'
import ItemDetailSheet from '../gallery/ItemDetailSheet.vue'
import {
  addAlbum,
  addTag,
  applyKeyword,
  clearFilters,
  clearSelection,
  deleteItem,
  dismissNotice,
  gallery,
  generateMissingCaptions,
  hasImportActivity,
  importSummary,
  loadMore,
  loadMoreTrash,
  loadTrash,
  purgeTrash,
  refreshAll,
  removeAlbum,
  removeTag,
  restoreTrashItem,
  restoreViewMode,
  runBatch,
  selectAllVisible,
  setAlbumFilter,
  setTagFilter,
  setUnfiledFilter,
  setViewMode,
  toggleSelected,
  toggleSelectionMode,
} from '../stores/gallery'

const emit = defineEmits<{ (event: 'close'): void }>()

type Sheet = 'album' | 'tag' | 'storage' | 'batch-album' | 'batch-tag' | null
type Mode = 'gallery' | 'trash'

interface ConfirmState {
  title: string
  message: string
  label: string
  action: () => Promise<unknown> | unknown
}

const mode = ref<Mode>('gallery')
const sheet = ref<Sheet>(null)
const importOpen = ref(false)
const detailItem = ref<GalleryItem | null>(null)
const searchText = ref('')
const actionError = ref('')
const captionBatchBusy = ref(false)
const captionBatchMsg = ref('')
const pendingCaptionCount = computed(
  () => gallery.items.filter((item) => item.caption_pending === true).length,
)

async function runGenerateMissingCaptions(): Promise<void> {
  if (captionBatchBusy.value) return
  captionBatchBusy.value = true
  captionBatchMsg.value = ''
  try {
    const result = await generateMissingCaptions()
    captionBatchMsg.value = result.ok
      ? `已为 ${result.done ?? 0} 张照片生成画面描述`
      : `已生成 ${result.done ?? 0}/${result.total ?? 0} 张；后续未生成原因：${result.error}`
  } finally {
    captionBatchBusy.value = false
  }
}
const actionBusy = ref(false)
const confirmDialog = ref<ConfirmState | null>(null)
const confirmBusy = ref(false)
const newAlbumName = ref('')
const newTagName = ref('')
const batchAlbumId = ref('')
const batchTags = ref('')
const thumbs = reactive<Record<string, string>>({})
const thumbFailed = reactive<Record<string, boolean>>({})
const trashThumbs = reactive<Record<string, string>>({})
const trashThumbFailed = reactive<Record<string, boolean>>({})

let backHandle: PluginListenerHandle | null = null
let searchTimer: ReturnType<typeof setTimeout> | null = null
let pressTimer: ReturnType<typeof setTimeout> | null = null
/** 长按刚触发多选时，随后的 click 不应再切换一次（否则会“选上又取消”）。 */
let pressTriggered = false

const selectionCount = computed(() => gallery.selected.length)
const items = computed(() => gallery.items)
const trashItems = computed(() => gallery.trashItems)
const hasFilters = computed(
  () => !!(gallery.albumFilter || gallery.unfiledFilter || gallery.tagFilter || gallery.keyword))
const albumLabel = computed(() => {
  if (gallery.unfiledFilter) return '未整理'
  if (!gallery.albumFilter) return '全部照片'
  return gallery.albums.find((album) => album.album_id === gallery.albumFilter)?.name || '相册'
})
const tagLabel = computed(() => gallery.tagFilter || '全部标签')
const importActive = computed(() => importSummary.value.active)
const storageText = computed(() => {
  if (!gallery.storage) return '占用 —'
  return `${gallery.storage.items} 张 · ${formatBytes(gallery.storage.bytes)}`
})
const aiText = computed(() => {
  if (gallery.aiAccess === null) return 'AI 访问状态未知'
  return gallery.aiAccess
    ? 'AI 可检索图库（已开启）'
    : 'AI 未开启：模型检索不到图库（可在电脑端开启）'
})

function ensureThumb(docId: string): void {
  if (!docId || thumbs[docId] || thumbFailed[docId]) return
  void loadGalleryThumbUrl(docId).then((url) => {
    if (url) thumbs[docId] = url
    else thumbFailed[docId] = true
  })
}

/** 最近删除条目的原件已挪进回收目录：预览走回收目录缩略图端点，不再请求 /assets。 */
function ensureTrashThumb(item: GalleryItem): void {
  const docId = String(item.doc_id || '')
  if (!docId || trashThumbs[docId] || trashThumbFailed[docId]) return
  void loadTrashThumbnailUrl(item.library_id || 'gallery', docId).then((url) => {
    if (url) trashThumbs[docId] = url
    else trashThumbFailed[docId] = true
  })
}

watch(
  () => gallery.items,
  () => {
    for (const item of gallery.items) ensureThumb(String(item.doc_id || ''))
  },
  { immediate: true },
)

watch(
  () => gallery.trashItems,
  () => {
    for (const item of gallery.trashItems) ensureTrashThumb(item)
  },
  { immediate: true },
)

watch(searchText, (value) => {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    searchTimer = null
    if (value.trim() === gallery.keyword) return
    void applyKeyword(value)
  }, 350)
})

function tagsOf(item: GalleryItem): string[] {
  return tagNames(item)
}

function expiresLabel(item: GalleryItem): string {
  const days = daysUntil(item.expires_at)
  if (days === null) return ''
  return days <= 0 ? '即将清理' : `剩 ${days} 天`
}

function closeSheet(): void {
  sheet.value = null
  actionError.value = ''
}

function openTrash(): void {
  mode.value = 'trash'
  clearSelection()
  toggleSelectionMode(false)
  void loadTrash(true)
}

function backToGallery(): void {
  mode.value = 'gallery'
  actionError.value = ''
  void refreshAll()
}

function onItemClick(item: GalleryItem): void {
  if (pressTriggered) {
    pressTriggered = false
    return
  }
  if (gallery.selectionMode) {
    toggleSelected(item.doc_id)
    return
  }
  detailItem.value = item
}

function onPressStart(item: GalleryItem): void {
  if (pressTimer) clearTimeout(pressTimer)
  pressTimer = setTimeout(() => {
    pressTimer = null
    pressTriggered = true
    if (!gallery.selectionMode) toggleSelectionMode(true)
    if (!gallery.selected.includes(item.doc_id)) toggleSelected(item.doc_id)
  }, 500)
}

function onPressEnd(): void {
  if (pressTimer) {
    clearTimeout(pressTimer)
    pressTimer = null
  }
}

function askConfirm(state: ConfirmState): void {
  actionError.value = ''
  confirmDialog.value = state
}

async function runConfirm(): Promise<void> {
  const current = confirmDialog.value
  if (!current || confirmBusy.value) return
  confirmBusy.value = true
  try {
    await current.action()
  } finally {
    confirmBusy.value = false
    confirmDialog.value = null
  }
}

function askDeleteItem(docId: string): void {
  askConfirm({
    title: '移入最近删除？',
    message: `照片会进入「最近删除」，保留 ${gallery.retentionDays} 天，期间可以恢复；到期或清空后才会永久删除并释放空间。`,
    label: '移入最近删除',
    action: async () => {
      const result = await deleteItem(docId)
      if (!result.ok) {
        actionError.value = result.error
        return
      }
      detailItem.value = null
    },
  })
}

function askBatchDelete(): void {
  const docIds = [...gallery.selected]
  if (!docIds.length) return
  askConfirm({
    title: `删除 ${docIds.length} 张照片？`,
    message: `照片会进入「最近删除」，保留 ${gallery.retentionDays} 天，期间可以恢复；到期或清空后才会永久删除并释放空间。`,
    label: '删除',
    action: async () => {
      await runBatch({ action: 'delete', docIds })
    },
  })
}

function applyBatchAlbum(): void {
  const docIds = [...gallery.selected]
  if (!docIds.length) return
  actionBusy.value = true
  void runBatch({
    action: 'set_album',
    docIds,
    albumId: batchAlbumId.value || null,
  }).finally(() => {
    actionBusy.value = false
    closeSheet()
    batchAlbumId.value = ''
  })
}

function applyBatchTags(): void {
  const names = batchTags.value
    .split(/[,，、;；]/)
    .map((name) => name.trim())
    .filter(Boolean)
  if (!names.length) {
    actionError.value = '请先填写要添加的标签'
    return
  }
  const docIds = [...gallery.selected]
  if (!docIds.length) return
  actionBusy.value = true
  void runBatch({ action: 'add_tags', docIds, tags: names }).finally(() => {
    actionBusy.value = false
    closeSheet()
    batchTags.value = ''
  })
}

async function createAlbum(): Promise<void> {
  actionBusy.value = true
  const result = await addAlbum(newAlbumName.value)
  actionBusy.value = false
  actionError.value = result.ok ? '' : result.error
  if (result.ok) newAlbumName.value = ''
}

async function createTag(): Promise<void> {
  actionBusy.value = true
  const result = await addTag(newTagName.value)
  actionBusy.value = false
  actionError.value = result.ok ? '' : result.error
  if (result.ok) newTagName.value = ''
}

function askRemoveAlbum(albumId: string, name: string): void {
  askConfirm({
    title: `删除相册「${name}」？`,
    message: '相册里的照片不会被删，只会回到「未整理」。',
    label: '删除相册',
    action: async () => {
      const result = await removeAlbum(albumId)
      if (!result.ok) actionError.value = result.error
      else sheet.value = null
    },
  })
}

function askRemoveTag(tagId: string, name: string): void {
  askConfirm({
    title: `删除标签「${name}」？`,
    message: '照片不会被删，只会解除这个标签。',
    label: '删除标签',
    action: async () => {
      const result = await removeTag(tagId, name)
      if (!result.ok) actionError.value = result.error
      else sheet.value = null
    },
  })
}

function askPurgeTrash(): void {
  askConfirm({
    title: '清空最近删除？',
    message: `照片、索引与回收目录里的原件会被永久删除并释放空间，无法恢复（只清空已到期或已删除的照片，保留期 ${gallery.retentionDays} 天）。`,
    label: '清空并释放空间',
    action: async () => {
      const result = await purgeTrash()
      if (!result.ok) actionError.value = result.error
    },
  })
}

async function restoreOne(docId: string): Promise<void> {
  const result = await restoreTrashItem(docId)
  if (!result.ok) actionError.value = result.error
}

function pickAlbumFilter(albumId: string): void {
  void setAlbumFilter(albumId)
  sheet.value = null
}

function pickUnfiledFilter(): void {
  void setUnfiledFilter(true)
  sheet.value = null
}

function pickTagFilter(name: string): void {
  void setTagFilter(name)
  sheet.value = null
}

function toggleMode(): void {
  if (mode.value === 'trash') backToGallery()
  else openTrash()
}

onMounted(() => {
  void restoreViewMode()
  void refreshAll()
  CapacitorApp.addListener('backButton', () => {
    if (confirmDialog.value) {
      confirmDialog.value = null
      return
    }
    if (sheet.value) {
      closeSheet()
      return
    }
    if (detailItem.value) {
      detailItem.value = null
      return
    }
    if (importOpen.value) {
      importOpen.value = false
      return
    }
    if (mode.value === 'trash') {
      backToGallery()
      return
    }
    if (gallery.selectionMode) {
      toggleSelectionMode(false)
      return
    }
    emit('close')
  }).then((handle) => { backHandle = handle }).catch(() => {})
})

onUnmounted(() => {
  if (searchTimer) clearTimeout(searchTimer)
  if (pressTimer) clearTimeout(pressTimer)
  void backHandle?.remove()
  backHandle = null
  detailItem.value = null
  importOpen.value = false
  confirmDialog.value = null
  mode.value = 'gallery'
  toggleSelectionMode(false)
})
</script>

<template>
  <div class="gallery-shell" role="dialog" aria-label="图库">
    <header class="gallery-header">
      <button class="icon-btn" aria-label="返回对话" @click="emit('close')">←</button>
      <span class="gallery-title">{{ mode === 'trash' ? '最近删除' : '图库' }}</span>
      <template v-if="mode === 'gallery'">
        <button
          v-if="!gallery.selectionMode"
          class="text-btn"
          type="button"
          data-testid="gallery-select"
          @click="toggleSelectionMode(true)"
        >选择</button>
        <button v-else class="text-btn" type="button" @click="toggleSelectionMode(false)">取消</button>
        <button
          class="icon-btn"
          type="button"
          aria-label="导入图片"
          data-testid="gallery-import"
          @click="importOpen = true"
        >＋</button>
      </template>
      <button v-else class="text-btn" type="button" @click="backToGallery">返回图库</button>
    </header>

    <div class="gallery-strip">
      <button type="button" class="strip-chip" @click="sheet = 'album'">相册：{{ albumLabel }} ▾</button>
      <button type="button" class="strip-chip" @click="sheet = 'tag'">标签：{{ tagLabel }} ▾</button>
      <button type="button" class="strip-chip" @click="toggleMode">
        {{ mode === 'trash' ? '照片' : '最近删除' }}
      </button>
      <button
        type="button"
        class="strip-chip"
        :class="{ active: gallery.viewMode === 'list' }"
        @click="setViewMode(gallery.viewMode === 'grid' ? 'list' : 'grid')"
      >{{ gallery.viewMode === 'grid' ? '网格' : '列表' }}</button>
      <button type="button" class="strip-chip" @click="sheet = 'storage'">{{ storageText }}</button>
    </div>

    <div v-if="mode === 'gallery'" class="gallery-searchbar">
      <input
        v-model="searchText"
        type="search"
        class="gallery-search"
        placeholder="搜索备注、标签、画面文字"
        data-testid="gallery-search"
      />
      <button v-if="hasFilters" type="button" class="mini-btn" @click="clearFilters(); searchText = ''">
        清除
      </button>
    </div>

    <button
      v-if="importActive"
      type="button"
      class="import-strip"
      @click="importOpen = true"
    >
      正在导入 {{ importSummary.done }}/{{ importSummary.total }}…点此查看进度
    </button>

    <button
      v-if="pendingCaptionCount > 0"
      type="button"
      class="import-strip"
      :disabled="captionBatchBusy"
      data-testid="gallery-gen-missing-captions"
      @click="runGenerateMissingCaptions"
    >
      {{
        captionBatchBusy
          ? '正在生成画面描述…'
          : `为列表中 ${pendingCaptionCount} 张缺描述照片生成画面描述`
      }}
    </button>
    <p v-if="captionBatchMsg" class="gallery-notice" data-testid="gallery-caption-msg">
      {{ captionBatchMsg }}
    </p>

    <button v-if="gallery.notice" type="button" class="gallery-notice" @click="dismissNotice">
      {{ gallery.notice }}
      <span v-if="gallery.failures.length" class="notice-sub">（点按关闭；失败明细见下）</span>
    </button>
    <ul v-if="gallery.failures.length" class="gallery-failures">
      <li v-for="(failure, index) in gallery.failures" :key="`${index}-${failure}`">{{ failure }}</li>
    </ul>
    <p v-if="gallery.error" class="gallery-error" role="alert">{{ gallery.error }}</p>
    <p v-if="actionError" class="gallery-error" role="alert">{{ actionError }}</p>

    <main class="gallery-body">
      <template v-if="mode === 'gallery'">
        <p
          v-if="gallery.keyword && gallery.searchTotal !== null"
          class="gallery-result-count"
          data-testid="gallery-search-total"
        >找到 {{ gallery.searchTotal }} 张</p>

        <p v-if="gallery.loading && !items.length" class="gallery-placeholder">正在加载…</p>
        <div v-else-if="!items.length" class="gallery-empty">
          <div class="empty-icon">🖼</div>
          <p v-if="hasFilters">没有符合条件的照片。换个关键词，或清除筛选再看看。</p>
          <p v-else>
            图库还是空的。点右上角「＋」从相册选择、拍照，
            或在聊天图片上点「存入图库」。
          </p>
          <button v-if="!hasFilters" class="warm-btn" type="button" @click="importOpen = true">
            导入图片
          </button>
        </div>

        <div v-else :class="gallery.viewMode === 'grid' ? 'gallery-grid' : 'gallery-list'">
          <button
            v-for="item in items"
            :key="item.doc_id"
            type="button"
            class="gallery-card"
            :class="{ selected: gallery.selected.includes(item.doc_id) }"
            :data-doc-id="item.doc_id"
            @click="onItemClick(item)"
            @pointerdown="onPressStart(item)"
            @pointerup="onPressEnd"
            @pointerleave="onPressEnd"
            @pointercancel="onPressEnd"
          >
            <span class="gallery-thumb">
              <img v-if="thumbs[item.doc_id]" :src="thumbs[item.doc_id]" alt="" loading="lazy" />
              <span v-else class="thumb-placeholder">
                {{ thumbFailed[item.doc_id] ? '预览失败' : '…' }}
              </span>
              <span v-if="gallery.selectionMode" class="select-dot">
                {{ gallery.selected.includes(item.doc_id) ? '✓' : '' }}
              </span>
            </span>
            <span v-if="gallery.viewMode === 'list'" class="gallery-card-body">
              <span class="gallery-card-title">{{ itemLabel(item) }}</span>
              <span v-if="item.note" class="gallery-card-note">{{ item.note }}</span>
              <span class="gallery-card-meta">
                {{ item.album_name || '未整理' }} · {{ formatDate(item.created_at) }}
              </span>
              <span v-if="tagsOf(item).length" class="gallery-card-tags">
                <span v-for="name in tagsOf(item)" :key="name" class="gallery-chip">{{ name }}</span>
              </span>
            </span>
          </button>
        </div>

        <button v-if="gallery.cursor" type="button" class="load-more" @click="loadMore">
          {{ gallery.loadingMore ? '加载中…' : '加载更多' }}
        </button>
      </template>

      <template v-else>
        <p class="trash-hint">
          删掉的照片在这里保留 {{ gallery.retentionDays }} 天，原件存放在回收目录，可以恢复；到期或清空后会永久删除原件并释放空间，无法找回。
        </p>
        <p v-if="gallery.trashLoading && !trashItems.length" class="gallery-placeholder">正在加载…</p>
        <div v-else-if="!trashItems.length" class="gallery-empty">
          <div class="empty-icon">🗑</div>
          <p>最近删除是空的。删掉的照片会在这里保留 {{ gallery.retentionDays }} 天，可随时恢复。</p>
        </div>
        <div v-else class="gallery-grid">
          <div v-for="item in trashItems" :key="item.doc_id" class="gallery-card trash-card">
            <span class="gallery-thumb">
              <img v-if="trashThumbs[item.doc_id]" :src="trashThumbs[item.doc_id]" alt="" loading="lazy" />
              <span v-else class="thumb-placeholder">
                {{ trashThumbFailed[item.doc_id] ? '预览失败' : '…' }}
              </span>
            </span>
            <span class="trash-days">{{ expiresLabel(item) }}</span>
            <button class="mini-btn restore-btn" type="button" @click="restoreOne(item.doc_id)">
              恢复
            </button>
          </div>
        </div>
        <div class="trash-actions">
          <button v-if="gallery.trashCursor" type="button" class="ghost-btn" @click="loadMoreTrash">
            加载更多
          </button>
          <button
            v-if="trashItems.length"
            type="button"
            class="ghost-btn danger-text"
            data-testid="gallery-purge-trash"
            @click="askPurgeTrash"
          >清空最近删除</button>
        </div>
      </template>
    </main>

    <footer v-if="gallery.selectionMode" class="gallery-batchbar">
      <span class="batch-count">已选 {{ selectionCount }} 张</span>
      <button type="button" class="mini-btn" :disabled="!selectionCount" @click="selectAllVisible">全选</button>
      <button type="button" class="mini-btn" :disabled="!selectionCount" @click="sheet = 'batch-album'">加相册</button>
      <button type="button" class="mini-btn" :disabled="!selectionCount" @click="sheet = 'batch-tag'">加标签</button>
      <button type="button" class="mini-btn danger-text" :disabled="!selectionCount" @click="askBatchDelete">删除</button>
    </footer>

    <!-- 相册面板：过滤 + 新建 + 删除（照片回「未整理」） -->
    <div v-if="sheet === 'album'" class="gallery-sheet-backdrop" @click.self="closeSheet">
      <section class="gallery-sheet" aria-label="相册">
        <header class="sheet-head">
          <strong>相册</strong>
          <button class="sheet-close" aria-label="关闭相册面板" @click="closeSheet">✕</button>
        </header>
        <div class="sheet-body">
          <button type="button" class="gallery-pick-row" @click="pickAlbumFilter('')">
            <span>全部照片</span>
            <span class="pick-mark">{{ !gallery.albumFilter && !gallery.unfiledFilter ? '✓' : '' }}</span>
          </button>
          <button
            type="button"
            class="gallery-pick-row"
            data-testid="gallery-unfiled-filter"
            @click="pickUnfiledFilter"
          >
            <span>未整理</span>
            <span class="pick-count">{{ gallery.storage?.unfiled?.items ?? 0 }} 张</span>
            <span class="pick-mark">{{ gallery.unfiledFilter ? '✓' : '' }}</span>
          </button>
          <div
            v-for="album in gallery.albums"
            :key="album.album_id"
            class="gallery-pick-row"
          >
            <button type="button" class="pick-main" @click="pickAlbumFilter(album.album_id)">
              <span>{{ album.name }}</span>
              <span class="pick-count">{{ album.item_count || 0 }} 张</span>
              <span class="pick-mark">{{ gallery.albumFilter === album.album_id ? '✓' : '' }}</span>
            </button>
            <button
              type="button"
              class="mini-btn danger-text"
              @click="askRemoveAlbum(album.album_id, album.name)"
            >删除</button>
          </div>
          <div class="gallery-create-row">
            <input v-model="newAlbumName" type="text" placeholder="新相册名" maxlength="60" />
            <button class="warm-btn" type="button" :disabled="actionBusy" @click="createAlbum">新建</button>
          </div>
          <p v-if="actionError" class="sheet-warn fail">{{ actionError }}</p>
          <p class="sheet-hint">删除相册只把照片放回「未整理」，不会删照片。</p>
        </div>
      </section>
    </div>

    <!-- 标签面板 -->
    <div v-if="sheet === 'tag'" class="gallery-sheet-backdrop" @click.self="closeSheet">
      <section class="gallery-sheet" aria-label="标签">
        <header class="sheet-head">
          <strong>标签</strong>
          <button class="sheet-close" aria-label="关闭标签面板" @click="closeSheet">✕</button>
        </header>
        <div class="sheet-body">
          <button type="button" class="gallery-pick-row" @click="pickTagFilter('')">
            <span>全部标签</span>
            <span class="pick-mark">{{ gallery.tagFilter ? '' : '✓' }}</span>
          </button>
          <div v-for="tag in gallery.tags" :key="tag.tag_id" class="gallery-pick-row">
            <button type="button" class="pick-main" @click="pickTagFilter(tag.name)">
              <span>{{ tag.name }}</span>
              <span class="pick-count">{{ tag.item_count || 0 }} 张</span>
              <span class="pick-mark">{{ gallery.tagFilter === tag.name ? '✓' : '' }}</span>
            </button>
            <button
              type="button"
              class="mini-btn danger-text"
              @click="askRemoveTag(tag.tag_id, tag.name)"
            >删除</button>
          </div>
          <div class="gallery-create-row">
            <input v-model="newTagName" type="text" placeholder="新标签名" maxlength="40" />
            <button class="warm-btn" type="button" :disabled="actionBusy" @click="createTag">新建</button>
          </div>
          <p v-if="actionError" class="sheet-warn fail">{{ actionError }}</p>
          <p class="sheet-hint">删除标签只解除绑定，照片不会被删。</p>
        </div>
      </section>
    </div>

    <!-- 存储占用 -->
    <div v-if="sheet === 'storage'" class="gallery-sheet-backdrop" @click.self="closeSheet">
      <section class="gallery-sheet" aria-label="存储占用">
        <header class="sheet-head">
          <strong>存储占用</strong>
          <button class="sheet-close" aria-label="关闭占用面板" @click="closeSheet">✕</button>
        </header>
        <div class="sheet-body">
          <p v-if="!gallery.storage" class="sheet-hint">正在统计…</p>
          <template v-else>
            <div class="storage-row"><span>在架照片</span><span>{{ gallery.storage.items }} 张 · {{ formatBytes(gallery.storage.bytes) }}</span></div>
            <div class="storage-row"><span>最近删除</span><span>{{ gallery.storage.trash_items }} 张 · {{ formatBytes(gallery.storage.trash_bytes) }}</span></div>
            <div class="storage-row"><span>未整理</span><span>{{ gallery.storage.unfiled.items }} 张 · {{ formatBytes(gallery.storage.unfiled.bytes) }}</span></div>
            <div v-for="album in gallery.storage.albums" :key="album.album_id" class="storage-row">
              <span>{{ album.name }}</span><span>{{ album.items }} 张 · {{ formatBytes(album.bytes) }}</span>
            </div>
          </template>
          <p class="sheet-hint">{{ aiText }}</p>
          <p v-if="gallery.indexState" class="sheet-hint">索引状态：{{ gallery.indexState }}</p>
          <button type="button" class="ghost-btn full-btn" @click="closeSheet(); openTrash()">查看最近删除</button>
        </div>
      </section>
    </div>

    <!-- 批量加相册 -->
    <div v-if="sheet === 'batch-album'" class="gallery-sheet-backdrop" @click.self="closeSheet">
      <section class="gallery-sheet" aria-label="批量加相册">
        <header class="sheet-head">
          <strong>把 {{ selectionCount }} 张归到一个相册</strong>
          <button class="sheet-close" aria-label="关闭" @click="closeSheet">✕</button>
        </header>
        <div class="sheet-body">
          <select v-model="batchAlbumId" class="gallery-select">
            <option value="">未整理</option>
            <option v-for="album in gallery.albums" :key="album.album_id" :value="album.album_id">
              {{ album.name }}
            </option>
          </select>
          <button class="warm-btn full-btn" type="button" :disabled="actionBusy" @click="applyBatchAlbum">
            {{ actionBusy ? '处理中…' : '确定' }}
          </button>
          <p v-if="actionError" class="sheet-warn fail">{{ actionError }}</p>
        </div>
      </section>
    </div>

    <!-- 批量加标签 -->
    <div v-if="sheet === 'batch-tag'" class="gallery-sheet-backdrop" @click.self="closeSheet">
      <section class="gallery-sheet" aria-label="批量加标签">
        <header class="sheet-head">
          <strong>给 {{ selectionCount }} 张加标签</strong>
          <button class="sheet-close" aria-label="关闭" @click="closeSheet">✕</button>
        </header>
        <div class="sheet-body">
          <input v-model="batchTags" type="text" placeholder="例如：旅行, 海边（逗号分隔）" />
          <button class="warm-btn full-btn" type="button" :disabled="actionBusy" @click="applyBatchTags">
            {{ actionBusy ? '处理中…' : '确定' }}
          </button>
          <p v-if="actionError" class="sheet-warn fail">{{ actionError }}</p>
          <p class="sheet-hint">不存在的标签会自动创建。</p>
        </div>
      </section>
    </div>

    <ImportSheet :open="importOpen" @close="importOpen = false" />
    <ItemDetailSheet
      :item="detailItem"
      @close="detailItem = null"
      @delete="askDeleteItem"
    />

    <div v-if="confirmDialog" class="gallery-dialog-backdrop" @click.self="confirmDialog = null">
      <div class="gallery-dialog" role="alertdialog" :aria-label="confirmDialog.title">
        <h3>{{ confirmDialog.title }}</h3>
        <p>{{ confirmDialog.message }}</p>
        <div class="dialog-actions">
          <button type="button" class="ghost-btn" :disabled="confirmBusy" @click="confirmDialog = null">取消</button>
          <button type="button" class="warm-btn" :disabled="confirmBusy" @click="runConfirm">
            {{ confirmBusy ? '处理中…' : confirmDialog.label }}
          </button>
        </div>
      </div>
    </div>

    <button
      v-if="hasImportActivity() && !importOpen"
      type="button"
      class="import-fab"
      aria-label="查看导入进度"
      @click="importOpen = true"
    >导入中</button>
  </div>
</template>
