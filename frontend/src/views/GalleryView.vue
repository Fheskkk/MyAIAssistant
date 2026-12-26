<script setup lang="ts">
/**
 * GalleryView（/gallery）——电脑端图库主界面。
 *
 * 只消费图库端点（`src/api/knowledge.ts`）：
 * - 列表按相册 / 未整理 / 标签过滤，服务端游标分页；有关键词时走 `.../search`
 *   （相关度排序 + 游标分页 + total），关键词覆盖备注、标签、标题/文件名与画面描述。
 * - 上传 = `POST .../images`（服务端做画面描述 + 文本索引；音视频 415 拦截）。
 * - 删除 = 进统一「最近删除」（原件挪进 data/knowledge_trash/gallery/，保留期内可恢复），
 *   清空或到期才永久删除原件并释放空间。
 * - 批量：加相册 / 加标签 / 删除（逐条报告失败，界面区分「全部失败」与「部分失败」）。
 *
 * 不做（设计边界）：以图搜图、逐库 embedding 选择（恒「跟随全局」）。
 * 缩略图由服务端切图并缓存，这里经 AuthedImage 带认证头取图片字节。
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import {
  batchGalleryItems,
  createAlbum,
  createTag,
  deleteAlbum,
  deleteGalleryItem,
  deleteTag,
  galleryStorage,
  generateGalleryItemCaption,
  listAlbums,
  listGalleryItems,
  listLibraries,
  listTags,
  listTrash,
  purgeTrash,
  renameAlbum,
  renameTag,
  restoreTrashItem,
  searchGallery,
  updateGalleryItem,
  uploadGalleryImage,
} from '../api/knowledge'
import type {
  GalleryAlbum,
  GalleryItem,
  GalleryStorage,
  GalleryTag,
  LibraryIndexStatus,
  TrashPage,
} from '../api/knowledge'
import { currentApiBase, joinUrl, ApiError } from '../api/client'
import AuthedImage from '../components/AuthedImage.vue'
import ErrorBanner from '../components/ErrorBanner.vue'
import { connectionEpoch } from '../stores/connectionEpoch'

const GALLERY_LIBRARY = 'gallery'

type Tab = 'items' | 'trash'
type Layout = 'grid' | 'list'

const tab = ref<Tab>('items')
const layout = ref<Layout>('grid')
const loading = ref(false)
const errorText = ref('')
const notice = ref('')
const partialFailures = ref<string[]>([])

const items = ref<GalleryItem[]>([])
const nextCursor = ref<string | null>(null)
const albums = ref<GalleryAlbum[]>([])
const tags = ref<GalleryTag[]>([])
const storage = ref<GalleryStorage | null>(null)
const trash = ref<TrashPage | null>(null)
const indexState = ref<LibraryIndexStatus | null>(null)
const aiAccess = ref(false)

const keyword = ref('')
const albumFilter = ref('')
const unfiledFilter = ref(false)
const tagFilter = ref('')
const appliedKeyword = ref('')
const searchTotal = ref<number | null>(null)

const selected = ref<Set<string>>(new Set())
const batchBusy = ref(false)
const batchAlbum = ref('')
const batchTags = ref('')

const uploading = ref(false)
const uploadProgress = reactive({ done: 0, total: 0 })
const fileInput = ref<HTMLInputElement | null>(null)

const pendingAlbumName = ref('')
const pendingTagName = ref('')
const editingAlbumId = ref('')
const editingAlbumName = ref('')
const editingTagId = ref('')
const editingTagName = ref('')
const confirmDeleteAlbum = ref('')
const confirmDeleteTag = ref('')
const confirmPurge = ref(false)
const purging = ref(false)
const restoringId = ref('')
const deletingId = ref('')
const detailItem = ref<GalleryItem | null>(null)
const detailNote = ref('')
const detailTitle = ref('')
const detailAlbum = ref('')
const detailTags = ref('')
const detailSaving = ref(false)
const detailError = ref('')

const hasSelection = computed(() => selected.value.size > 0)
const selectionCount = computed(() => selected.value.size)
const isFiltered = computed(
  () => Boolean(
    appliedKeyword.value || albumFilter.value || unfiledFilter.value || tagFilter.value))
const currentAlbumName = computed(() => {
  if (!albumFilter.value) return ''
  return albums.value.find((item) => item.album_id === albumFilter.value)?.name || ''
})
const galleryAiText = computed(() =>
  aiAccess.value
    ? 'AI 可以检索图库（备注、标签与画面描述都会被模型看到）'
    : 'AI 访问已关闭：模型检索不到图库（可在「记忆 → 知识库」里显式开启）')

function formatBytes(bytes: number | null | undefined): string {
  const value = Number(bytes || 0)
  if (value <= 0) return '0 B'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function formatDate(value: string | null | undefined): string {
  if (!value) return ''
  const text = String(value)
  const date = new Date(text)
  if (Number.isNaN(date.getTime())) return text.slice(0, 10)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

function daysLeft(expiresAt: string | null | undefined): number | null {
  if (!expiresAt) return null
  const date = new Date(String(expiresAt))
  if (Number.isNaN(date.getTime())) return null
  const diff = date.getTime() - Date.now()
  return Math.max(0, Math.ceil(diff / 86_400_000))
}

/** 缩略图地址：在架条目走服务端切图并缓存的 thumbnail 端点；最近删除条目走回收
 *  目录预览端点（失败由 AuthedImage 显示占位，不破版）。 */
function thumbUrl(item: GalleryItem, trashed = false): string {
  try {
    const base = `knowledge/libraries/${GALLERY_LIBRARY}`
    if (trashed || item.trash === true) {
      return joinUrl(
        currentApiBase(),
        `${base}/trash/${encodeURIComponent(item.doc_id)}/thumbnail`,
      )
    }
    return joinUrl(
      currentApiBase(),
      `${base}/items/${encodeURIComponent(item.doc_id)}/thumbnail`,
    )
  } catch {
    return ''
  }
}

/** 详情大图仍看原件（`url` 为 `/assets/{ast_id}`），不经缩略图降分辨率。 */
function originalUrl(item: GalleryItem): string {
  try {
    const path = item.url || `assets/${encodeURIComponent(item.asset_id)}`
    return joinUrl(currentApiBase(), path.replace(/^\/+/, ''))
  } catch {
    return ''
  }
}

function itemTitle(item: GalleryItem): string {
  if (item.title) return item.title
  if (item.note) return item.note.slice(0, 40)
  return item.filename || item.doc_id
}

function describeError(error: unknown): string {
  if (error instanceof ApiError) return error.message
  if (error instanceof Error) return error.message
  return '操作失败，请稍后重试'
}

function resetSelection(): void {
  selected.value = new Set()
}

function toggleSelect(docId: string): void {
  const next = new Set(selected.value)
  if (next.has(docId)) next.delete(docId)
  else next.add(docId)
  selected.value = next
}

function selectAllVisible(): void {
  selected.value = new Set(items.value.map((item) => item.doc_id))
}

/** 标签归一化：A9a 返回 `{tag_id,name}` 对象数组，旧数据可能是纯名字。
 *  两种形状都只取出名字，避免模板把对象渲染成 `[object Object]`。 */
function tagNames(item: GalleryItem): string[] {
  if (!Array.isArray(item.tags)) return []
  const names: string[] = []
  for (const tag of item.tags) {
    const raw = typeof tag === 'string' ? tag : String(tag?.name ?? '')
    const name = raw.trim()
    if (name && !names.includes(name)) names.push(name)
  }
  return names
}

/** 图库库元信息（AI 访问 + 索引状态）与目录、相册、标签、占用一起刷新。 */
async function loadMeta(): Promise<void> {
  const epoch = connectionEpoch.value
  try {
    const [libraries, albumBody, tagBody, storageBody] = await Promise.all([
      listLibraries({ includeIndex: true }),
      listAlbums(GALLERY_LIBRARY),
      listTags(GALLERY_LIBRARY),
      galleryStorage(GALLERY_LIBRARY),
    ])
    if (epoch !== connectionEpoch.value) return
    const gallery = (libraries.libraries || []).find(
      (item) => item.library_id === GALLERY_LIBRARY)
    aiAccess.value = Boolean(gallery?.ai_access)
    indexState.value = gallery?.index ?? null
    albums.value = albumBody.albums || []
    tags.value = tagBody.tags || []
    storage.value = storageBody
  } catch (error) {
    if (epoch !== connectionEpoch.value) return
    errorText.value = describeError(error)
  }
}

async function loadItems(reset = true): Promise<void> {
  if (reset) {
    items.value = []
    nextCursor.value = null
    searchTotal.value = null
    resetSelection()
  }
  loading.value = true
  errorText.value = ''
  const epoch = connectionEpoch.value
  const albumId = unfiledFilter.value ? undefined : (albumFilter.value || undefined)
  const cursor = reset ? null : nextCursor.value
  try {
    const page = appliedKeyword.value
      ? await searchGallery(GALLERY_LIBRARY, appliedKeyword.value, {
        album_id: albumId,
        unfiled: unfiledFilter.value || undefined,
        tag: tagFilter.value || undefined,
        cursor,
        limit: 60,
      })
      : await listGalleryItems(GALLERY_LIBRARY, {
        album_id: albumId,
        unfiled: unfiledFilter.value || undefined,
        tag: tagFilter.value || undefined,
        cursor,
        limit: 60,
      })
    if (epoch !== connectionEpoch.value) return
    if (appliedKeyword.value && 'total' in page && typeof page.total === 'number') {
      searchTotal.value = page.total
    }
    items.value = reset ? (page.items || []) : [...items.value, ...(page.items || [])]
    nextCursor.value = page.next_cursor ?? null
  } catch (error) {
    if (epoch !== connectionEpoch.value) return
    errorText.value = describeError(error)
  } finally {
    loading.value = false
  }
}

async function loadTrash(reset = true): Promise<void> {
  loading.value = true
  errorText.value = ''
  const epoch = connectionEpoch.value
  try {
    const page = await listTrash(GALLERY_LIBRARY, {
      cursor: reset ? null : (trash.value?.next_cursor ?? null),
      limit: 60,
    })
    if (epoch !== connectionEpoch.value) return
    trash.value = reset
      ? page
      : {
        ...page,
        items: [...(trash.value?.items || []), ...(page.items || [])],
      }
    if (page.purged_expired > 0) {
      notice.value = `已自动清理 ${page.purged_expired} 张到期照片并释放空间（保留 ${page.retention_days ?? 30} 天）`
    }
  } catch (error) {
    if (epoch !== connectionEpoch.value) return
    errorText.value = describeError(error)
  } finally {
    loading.value = false
  }
}

/** 重新拉列表与元信息。刻意不清 notice / partialFailures：调用方（删除、批量、
 *  上传）刚写好的结果提示必须留到用户看到，清空只发生在切换页签或发起新操作时。 */
async function reload(): Promise<void> {
  await loadMeta()
  if (tab.value === 'trash') await loadTrash(true)
  else await loadItems(true)
}

function applyFilters(): void {
  appliedKeyword.value = keyword.value.trim()
  tagFilter.value = ''
  void loadItems(true)
}

function pickAlbum(albumId: string): void {
  albumFilter.value = albumId
  unfiledFilter.value = false
  tagFilter.value = ''
  void loadItems(true)
}

function pickUnfiled(): void {
  unfiledFilter.value = true
  albumFilter.value = ''
  tagFilter.value = ''
  void loadItems(true)
}

function pickTag(name: string): void {
  tagFilter.value = tagFilter.value === name ? '' : name
  albumFilter.value = ''
  unfiledFilter.value = false
  void loadItems(true)
}

function clearAllFilters(): void {
  keyword.value = ''
  appliedKeyword.value = ''
  albumFilter.value = ''
  unfiledFilter.value = false
  tagFilter.value = ''
  void loadItems(true)
}

function switchTab(next: Tab): void {
  if (tab.value === next) return
  tab.value = next
  notice.value = ''
  partialFailures.value = []
  resetSelection()
  if (next === 'trash') void loadTrash(true)
  else void loadItems(true)
}

/** 与安卓端同口径：409 或 item_exists = 已在图库（重复跳过），不算上传失败。 */
function isDuplicateUploadError(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false
  return error.status === 409 || String(error.body?.error || '') === 'item_exists'
}

/** 多选上传：逐张调用（服务端逐张做画面描述）；失败逐条列出，重复单独计数。 */
async function onFilesPicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || [])
  input.value = ''
  if (!files.length) return
  uploading.value = true
  uploadProgress.done = 0
  uploadProgress.total = files.length
  partialFailures.value = []
  notice.value = ''
  errorText.value = ''
  let succeeded = 0
  let duplicated = 0
  for (const file of files) {
    try {
      await uploadGalleryImage(GALLERY_LIBRARY, file, file.name)
      succeeded += 1
    } catch (error) {
      if (isDuplicateUploadError(error)) duplicated += 1
      else partialFailures.value.push(`${file.name}：${describeError(error)}`)
    }
    uploadProgress.done += 1
  }
  uploading.value = false
  const failedCount = partialFailures.value.length
  if (!succeeded && !duplicated) {
    errorText.value = '这次没有图片入库成功，原因见下'
  } else if (!succeeded && duplicated && !failedCount) {
    notice.value = `${duplicated} 张均已在图库`
  } else {
    const parts: string[] = []
    if (succeeded) parts.push(`已存入 ${succeeded} 张`)
    if (duplicated) parts.push(`${duplicated} 张已在图库`)
    if (failedCount) parts.push(`失败 ${failedCount} 张（原因见下）`)
    notice.value = parts.join('，')
  }
  await reload()
}

async function removeItem(item: GalleryItem): Promise<void> {
  deletingId.value = item.doc_id
  errorText.value = ''
  try {
    const result = await deleteGalleryItem(GALLERY_LIBRARY, item.doc_id)
    const days = Number(result?.retention_days || 30)
    notice.value = `已移入最近删除，${Number.isFinite(days) && days > 0 ? days : 30} 天内可以恢复`
    await reload()
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    deletingId.value = ''
  }
}

async function runBatch(action: 'delete' | 'add_tags' | 'set_album'): Promise<void> {
  if (!hasSelection.value) return
  const docIds = Array.from(selected.value)
  batchBusy.value = true
  errorText.value = ''
  partialFailures.value = []
  try {
    const payload: {
      action: 'delete' | 'add_tags' | 'set_album'
      doc_ids: string[]
      album_id?: string | null
      tags?: string[]
    } = { action, doc_ids: docIds }
    if (action === 'add_tags') {
      const names = batchTags.value
        .split(/[,，、;；]/)
        .map((name) => name.trim())
        .filter(Boolean)
      if (!names.length) {
        errorText.value = '请先填写要添加的标签'
        return
      }
      payload.tags = names
    }
    if (action === 'set_album') {
      payload.album_id = batchAlbum.value && batchAlbum.value !== '__unfiled__'
        ? batchAlbum.value
        : null
    }
    const result = await batchGalleryItems(GALLERY_LIBRARY, payload)
    for (const failure of result.failed || []) {
      partialFailures.value.push(`${failure.doc_id}：${failure.error}`)
    }
    notice.value = result.failed?.length
      ? `批量完成：成功 ${result.succeeded} 个，失败 ${result.failed.length} 个`
      : `批量完成：${result.succeeded} 个`
    await reload()
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    batchBusy.value = false
  }
}

async function addAlbum(): Promise<void> {
  const name = pendingAlbumName.value.trim()
  if (!name) return
  try {
    await createAlbum(GALLERY_LIBRARY, name)
    pendingAlbumName.value = ''
    await loadMeta()
  } catch (error) {
    errorText.value = describeError(error)
  }
}

async function commitRenameAlbum(): Promise<void> {
  const albumId = editingAlbumId.value
  const name = editingAlbumName.value.trim()
  if (!albumId || !name) return
  try {
    await renameAlbum(GALLERY_LIBRARY, albumId, name)
    editingAlbumId.value = ''
    editingAlbumName.value = ''
    await loadMeta()
  } catch (error) {
    errorText.value = describeError(error)
  }
}

async function removeAlbum(albumId: string): Promise<void> {
  try {
    const result = await deleteAlbum(GALLERY_LIBRARY, albumId)
    confirmDeleteAlbum.value = ''
    notice.value = `相册已删除，${result.items_unfiled} 张照片回到「未整理」（照片没有被删）`
    if (albumFilter.value === albumId) albumFilter.value = ''
    await reload()
  } catch (error) {
    errorText.value = describeError(error)
  }
}

async function addTag(): Promise<void> {
  const name = pendingTagName.value.trim()
  if (!name) return
  try {
    await createTag(GALLERY_LIBRARY, name)
    pendingTagName.value = ''
    await loadMeta()
  } catch (error) {
    errorText.value = describeError(error)
  }
}

async function commitRenameTag(tagId: string, name: string): Promise<void> {
  const text = name.trim()
  if (!tagId || !text) return
  try {
    await renameTag(GALLERY_LIBRARY, tagId, text)
    await loadMeta()
  } catch (error) {
    errorText.value = describeError(error)
  }
}

async function removeTag(tagId: string): Promise<void> {
  try {
    const result = await deleteTag(GALLERY_LIBRARY, tagId)
    confirmDeleteTag.value = ''
    notice.value = `标签已删除，${result.items_untagged} 张照片只被解除标签（照片没有被删）`
    if (tagFilter.value) tagFilter.value = ''
    await reload()
  } catch (error) {
    errorText.value = describeError(error)
  }
}

async function restoreFromTrash(item: GalleryItem): Promise<void> {
  restoringId.value = item.doc_id
  try {
    await restoreTrashItem(GALLERY_LIBRARY, item.doc_id)
    notice.value = '已恢复到图库'
    await reload()
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    restoringId.value = ''
  }
}

async function emptyTrash(): Promise<void> {
  purging.value = true
  try {
    const result = await purgeTrash(GALLERY_LIBRARY)
    confirmPurge.value = false
    notice.value = `最近删除已清空：永久删除 ${Number(result.documents_removed || 0)} 张照片与原件，`
      + `释放 ${formatBytes(Number(result.bytes_freed || 0))}`
    await reload()
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    purging.value = false
  }
}

function openDetail(item: GalleryItem): void {
  detailItem.value = item
  detailTitle.value = item.title || ''
  detailNote.value = item.note || ''
  detailAlbum.value = item.album_id || ''
  detailTags.value = tagNames(item).join('、')
  detailError.value = ''
}

function closeDetail(): void {
  detailItem.value = null
  detailError.value = ''
}

const captionDetailBusy = ref(false)
const captionBatchBusy = ref(false)
const captionBatchMsg = ref('')
const pendingCaptionItems = computed(() =>
  items.value.filter((entry) => entry.caption_pending === true))

function replaceLoadedItem(updated: GalleryItem): void {
  items.value = items.value.map((entry) =>
    (entry.doc_id === updated.doc_id ? updated : entry))
}

async function generateDetailCaption(): Promise<void> {
  const item = detailItem.value
  if (!item || captionDetailBusy.value) return
  captionDetailBusy.value = true
  detailError.value = ''
  try {
    const updated = await generateGalleryItemCaption(
      item.library_id || GALLERY_LIBRARY, item.doc_id)
    detailItem.value = updated
    replaceLoadedItem(updated)
    notice.value = '画面描述已生成'
  } catch (err) {
    detailError.value = describeError(err)
  } finally {
    captionDetailBusy.value = false
  }
}

async function generateMissingCaptions(): Promise<void> {
  if (captionBatchBusy.value) return
  const targets = pendingCaptionItems.value.map((entry) => entry)
  captionBatchBusy.value = true
  captionBatchMsg.value = ''
  let done = 0
  try {
    for (const target of targets) {
      // 逐张补生成；第一张失败即中止（如未配识图模型时首张即 503，不连刷请求）。
      const updated = await generateGalleryItemCaption(
        target.library_id || GALLERY_LIBRARY, target.doc_id)
      replaceLoadedItem(updated)
      done += 1
    }
    notice.value = `已为 ${done} 张缺描述照片生成画面描述`
    captionBatchMsg.value = ''
  } catch (err) {
    captionBatchMsg.value = `已生成 ${done}/${targets.length} 张；后续未生成原因：${describeError(err)}`
  } finally {
    captionBatchBusy.value = false
  }
}

async function saveDetail(): Promise<void> {
  const item = detailItem.value
  if (!item) return
  detailSaving.value = true
  detailError.value = ''
  try {
    const updated = await updateGalleryItem(GALLERY_LIBRARY, item.doc_id, {
      title: detailTitle.value,
      note: detailNote.value,
      album_id: detailAlbum.value || null,
      tags: detailTags.value
        .split(/[,，、;；]/)
        .map((name) => name.trim())
        .filter(Boolean),
    })
    detailItem.value = updated
    notice.value = '已保存备注、相册与标签'
    await reload()
  } catch (error) {
    detailError.value = describeError(error)
  } finally {
    detailSaving.value = false
  }
}

watch(connectionEpoch, () => {
  void reload()
})

onMounted(() => {
  void reload()
})
</script>

<template>
  <div class="gallery-page">
    <div class="page-header gallery-header">
      <div>
        <div class="page-title">图库</div>
        <div class="page-desc">
          你主动收藏、导入或上传的图片。聊天里的图片不会自动进来，需要你在图片上点「存入图库」。
        </div>
      </div>
      <div class="gallery-header-actions">
        <span class="gallery-ai-chip" :class="{ on: aiAccess }" data-testid="gallery-ai-chip">
          {{ aiAccess ? 'AI 已可检索' : 'AI 未开启' }}
        </span>
        <label class="btn-sm gallery-upload" :class="{ disabled: uploading }">
          {{ uploading ? `入库中 ${uploadProgress.done}/${uploadProgress.total}` : '上传图片' }}
          <input
            ref="fileInput"
            type="file"
            accept="image/*"
            multiple
            :disabled="uploading"
            data-testid="gallery-upload-input"
            @change="onFilesPicked"
          />
        </label>
      </div>
    </div>

    <div class="gallery-layout">
      <aside class="gallery-side">
        <section class="gallery-side-block">
          <div class="gallery-side-title">相册</div>
          <button
            type="button"
            class="gallery-side-row"
            :class="{ active: !albumFilter && !unfiledFilter && !tagFilter }"
            @click="pickAlbum('')"
          >
            全部照片
            <span class="gallery-side-count">{{ storage?.items ?? 0 }}</span>
          </button>
          <button
            type="button"
            class="gallery-side-row"
            :class="{ active: unfiledFilter }"
            data-testid="gallery-unfiled-filter"
            @click="pickUnfiled"
          >
            未整理
            <span class="gallery-side-count">{{ storage?.unfiled.items ?? 0 }}</span>
          </button>
          <button
            v-for="album in albums"
            :key="album.album_id"
            type="button"
            class="gallery-side-row"
            :class="{ active: albumFilter === album.album_id }"
            @click="pickAlbum(album.album_id)"
          >
            <span class="gallery-side-name">
              <template v-if="editingAlbumId === album.album_id">
                <input
                  v-model="editingAlbumName"
                  class="gallery-inline-input"
                  data-testid="gallery-album-rename-input"
                  @click.stop
                  @keyup.enter="commitRenameAlbum"
                />
              </template>
              <template v-else>{{ album.name }}</template>
            </span>
            <span class="gallery-side-count">{{ album.item_count ?? 0 }}</span>
            <span class="gallery-side-tools" @click.stop>
              <button
                v-if="editingAlbumId !== album.album_id"
                type="button"
                class="gallery-mini"
                title="重命名相册"
                @click="editingAlbumId = album.album_id; editingAlbumName = album.name"
              >改</button>
              <button
                v-else
                type="button"
                class="gallery-mini"
                title="保存"
                @click="commitRenameAlbum"
              >存</button>
              <button
                type="button"
                class="gallery-mini danger"
                title="删除相册（照片回到未整理）"
                @click="confirmDeleteAlbum = album.album_id"
              >删</button>
            </span>
          </button>
          <div v-if="confirmDeleteAlbum" class="gallery-confirm">
            删除相册「{{ albums.find((a) => a.album_id === confirmDeleteAlbum)?.name }}」？
            照片会回到「未整理」，不会被删。
            <div class="gallery-confirm-actions">
              <button type="button" class="btn-sm" @click="removeAlbum(confirmDeleteAlbum)">确认删除</button>
              <button type="button" class="btn-sm" @click="confirmDeleteAlbum = ''">取消</button>
            </div>
          </div>
          <div class="gallery-side-add">
            <input
              v-model="pendingAlbumName"
              class="gallery-inline-input"
              placeholder="新建相册"
              data-testid="gallery-album-name"
              @keyup.enter="addAlbum"
            />
            <button type="button" class="btn-sm" @click="addAlbum">新建</button>
          </div>
        </section>

        <section class="gallery-side-block">
          <div class="gallery-side-title">标签</div>
          <div class="gallery-tags">
            <button
              v-for="tag in tags"
              :key="tag.tag_id"
              type="button"
              class="gallery-tag"
              :class="{ active: tagFilter === tag.name }"
              @click="pickTag(tag.name)"
            >
              <template v-if="editingTagId === tag.tag_id">
                <input
                  v-model="editingTagName"
                  class="gallery-inline-input"
                  data-testid="gallery-tag-rename-input"
                  @click.stop
                  @keyup.enter="commitRenameTag(tag.tag_id, editingTagName); editingTagId = ''"
                />
              </template>
              <template v-else>{{ tag.name }}</template>
              <span class="gallery-tag-count">{{ tag.item_count ?? 0 }}</span>
              <span class="gallery-tag-tools" @click.stop>
                <button
                  v-if="editingTagId !== tag.tag_id"
                  type="button"
                  class="gallery-mini"
                  title="重命名标签"
                  @click="editingTagId = tag.tag_id; editingTagName = tag.name"
                >改</button>
                <button
                  v-else
                  type="button"
                  class="gallery-mini"
                  title="保存"
                  @click="commitRenameTag(tag.tag_id, editingTagName); editingTagId = ''"
                >存</button>
                <button
                  type="button"
                  class="gallery-mini danger"
                  title="删除标签（只解绑）"
                  @click="confirmDeleteTag = tag.tag_id"
                >删</button>
              </span>
            </button>
          </div>
          <div v-if="confirmDeleteTag" class="gallery-confirm">
            删除标签「{{ tags.find((t) => t.tag_id === confirmDeleteTag)?.name }}」？
            只解除标签，照片不会被删。
            <div class="gallery-confirm-actions">
              <button type="button" class="btn-sm" @click="removeTag(confirmDeleteTag)">确认删除</button>
              <button type="button" class="btn-sm" @click="confirmDeleteTag = ''">取消</button>
            </div>
          </div>
          <div class="gallery-side-add">
            <input
              v-model="pendingTagName"
              class="gallery-inline-input"
              placeholder="新建标签"
              data-testid="gallery-tag-name"
              @keyup.enter="addTag"
            />
            <button type="button" class="btn-sm" @click="addTag">新建</button>
          </div>
        </section>

        <section v-if="storage" class="gallery-side-block" data-testid="gallery-storage">
          <div class="gallery-side-title">存储占用</div>
          <div class="gallery-storage-row">
            <span>在架照片</span>
            <span>{{ storage.items }} 张 · {{ formatBytes(storage.bytes) }}</span>
          </div>
          <div class="gallery-storage-row">
            <span>最近删除</span>
            <span>{{ storage.trash_items }} 张 · {{ formatBytes(storage.trash_bytes) }}</span>
          </div>
          <div class="gallery-storage-row">
            <span>未整理</span>
            <span>{{ storage.unfiled.items }} 张 · {{ formatBytes(storage.unfiled.bytes) }}</span>
          </div>
          <div
            v-for="album in storage.albums"
            :key="album.album_id"
            class="gallery-storage-row dim"
          >
            <span>{{ album.name }}</span>
            <span>{{ album.items }} 张 · {{ formatBytes(album.bytes) }}</span>
          </div>
        </section>

        <section v-if="indexState" class="gallery-side-block" data-testid="gallery-index">
          <div class="gallery-side-title">索引状态</div>
          <div class="gallery-index-line">
            <span class="gallery-index-state" :class="indexState.state">
              {{
                indexState.state === 'ready' ? '已就绪'
                  : indexState.state === 'partial' ? '部分待索引'
                    : indexState.state === 'indexing' ? '索引中'
                      : indexState.state === 'error' ? '索引异常' : '还没有图片'
              }}
            </span>
          </div>
          <div class="gallery-storage-row">
            <span>图片 / 片段 / 向量</span>
            <span>{{ indexState.documents }} / {{ indexState.chunks }} / {{ indexState.vectors }}</span>
          </div>
          <div v-if="indexState.missing_vectors > 0" class="gallery-storage-row dim">
            <span>待补向量</span>
            <span>{{ indexState.missing_vectors }}</span>
          </div>
          <div class="gallery-ai-note">{{ galleryAiText }}</div>
        </section>
      </aside>

      <main class="gallery-main">
        <div class="gallery-toolbar">
          <div class="gallery-tabs">
            <button
              type="button"
              class="gallery-tab"
              :class="{ active: tab === 'items' }"
              @click="switchTab('items')"
            >照片</button>
            <button
              type="button"
              class="gallery-tab"
              :class="{ active: tab === 'trash' }"
              data-testid="gallery-trash-tab"
              @click="switchTab('trash')"
            >最近删除<span v-if="storage?.trash_items">（{{ storage.trash_items }}）</span></button>
          </div>
          <template v-if="tab === 'items'">
            <input
              v-model="keyword"
              class="gallery-search"
              type="search"
              placeholder="搜备注、标签、画面里的文字"
              data-testid="gallery-search"
              @keyup.enter="applyFilters"
            />
            <button type="button" class="btn-sm" @click="applyFilters">搜索</button>
            <div class="gallery-layout-switch">
              <button
                type="button"
                class="gallery-mini"
                :class="{ active: layout === 'grid' }"
                title="网格视图"
                @click="layout = 'grid'"
              >▦</button>
              <button
                type="button"
                class="gallery-mini"
                :class="{ active: layout === 'list' }"
                title="列表视图"
                @click="layout = 'list'"
              >☰</button>
            </div>
          </template>
          <template v-else>
            <button
              type="button"
              class="btn-sm"
              :class="{ 'is-danger': confirmPurge }"
              :disabled="purging || !trash?.items?.length"
              data-testid="gallery-trash-purge"
              @click="confirmPurge ? emptyTrash() : (confirmPurge = true)"
            >
              {{ confirmPurge ? '确认清空（永久删除）' : '清空最近删除' }}
            </button>
            <button
              v-if="confirmPurge"
              type="button"
              class="btn-sm"
              @click="confirmPurge = false"
            >取消</button>
          </template>
        </div>

        <div v-if="isFiltered && tab === 'items'" class="gallery-filter-hint">
          正在筛选：{{ albumFilter ? `相册「${currentAlbumName}」` : '' }}
          {{ unfiledFilter ? '未整理' : '' }}
          {{ tagFilter ? `标签「${tagFilter}」` : '' }}
          {{ appliedKeyword ? `关键词「${appliedKeyword}」` : '' }}
          <span v-if="appliedKeyword && searchTotal !== null" data-testid="gallery-search-total">
            找到 {{ searchTotal }} 张
          </span>
          <button type="button" class="gallery-mini" @click="clearAllFilters">清除</button>
        </div>

        <div v-if="hasSelection" class="gallery-batch" data-testid="gallery-batch-bar">
          <span class="gallery-batch-count">已选 {{ selectionCount }} 张</span>
          <input
            v-model="batchTags"
            class="gallery-inline-input"
            placeholder="加标签（逗号分隔）"
            data-testid="gallery-batch-tags"
          />
          <button type="button" class="btn-sm" :disabled="batchBusy" @click="runBatch('add_tags')">加标签</button>
          <select v-model="batchAlbum" class="gallery-inline-input" data-testid="gallery-batch-album">
            <option value="">移到相册…</option>
            <option v-for="album in albums" :key="album.album_id" :value="album.album_id">
              {{ album.name }}
            </option>
            <option value="__unfiled__">未整理</option>
          </select>
          <button
            type="button"
            class="btn-sm"
            :disabled="batchBusy || !batchAlbum"
            @click="runBatch('set_album')"
          >移动</button>
          <button
            type="button"
            class="btn-sm is-danger"
            :disabled="batchBusy"
            data-testid="gallery-batch-delete"
            @click="runBatch('delete')"
          >删除</button>
          <button type="button" class="btn-sm" @click="resetSelection">取消选择</button>
          <button type="button" class="btn-sm" @click="selectAllVisible">全选本页</button>
        </div>

        <ErrorBanner v-if="errorText" :message="errorText" />
        <div v-if="notice" class="gallery-notice" data-testid="gallery-notice">{{ notice }}</div>
        <div v-if="pendingCaptionItems.length" class="gallery-notice" data-testid="gallery-caption-batch-bar">
          <span>列表中有 {{ pendingCaptionItems.length }} 张照片暂未生成画面描述。</span>
          <button
            type="button"
            class="btn-sm"
            :disabled="captionBatchBusy"
            data-testid="gallery-gen-missing-captions"
            @click="generateMissingCaptions"
          >{{ captionBatchBusy ? '正在生成…' : '补生成画面描述' }}</button>
        </div>
        <ErrorBanner v-if="captionBatchMsg" :message="captionBatchMsg" />
        <ul v-if="partialFailures.length" class="gallery-failures" data-testid="gallery-partial-failures">
          <li v-for="(reason, index) in partialFailures" :key="index">{{ reason }}</li>
        </ul>

        <div v-if="loading" class="gallery-state" data-testid="gallery-loading">正在加载…</div>

        <!-- 照片：网格 -->
        <div
          v-else-if="tab === 'items' && items.length && layout === 'grid'"
          class="gallery-grid"
          data-testid="gallery-grid"
        >
          <article
            v-for="item in items"
            :key="item.doc_id"
            class="gallery-card"
            :class="{ selected: selected.has(item.doc_id) }"
          >
            <div class="gallery-thumb" @click="openDetail(item)">
              <AuthedImage :src="thumbUrl(item)" :alt="itemTitle(item)" loading="lazy" />
              <span v-if="item.width && item.height" class="gallery-dims">
                {{ item.width }}×{{ item.height }}
              </span>
            </div>
            <label class="gallery-check">
              <input
                type="checkbox"
                :checked="selected.has(item.doc_id)"
                :data-doc-id="item.doc_id"
                @change="toggleSelect(item.doc_id)"
              />
            </label>
            <div class="gallery-card-body">
              <div class="gallery-card-title" :title="itemTitle(item)">{{ itemTitle(item) }}</div>
              <div v-if="item.note" class="gallery-card-note">{{ item.note }}</div>
              <div class="gallery-card-meta">
                <span>{{ item.album_name || '未整理' }}</span>
                <span>{{ formatDate(item.created_at) }}</span>
              </div>
              <div v-if="tagNames(item).length" class="gallery-card-tags">
                <span v-for="name in tagNames(item)" :key="name" class="gallery-chip">{{ name }}</span>
              </div>
              <div class="gallery-card-actions">
                <button type="button" class="gallery-mini" @click="openDetail(item)">编辑</button>
                <button
                  type="button"
                  class="gallery-mini danger"
                  :disabled="deletingId === item.doc_id"
                  @click="removeItem(item)"
                >{{ deletingId === item.doc_id ? '移入中…' : '删除' }}</button>
              </div>
            </div>
          </article>
        </div>

        <!-- 照片：列表 -->
        <table
          v-else-if="tab === 'items' && items.length && layout === 'list'"
          class="gallery-table"
          data-testid="gallery-list"
        >
          <thead>
            <tr>
              <th class="w-check"></th>
              <th>图片</th>
              <th>备注 / 标题</th>
              <th>相册</th>
              <th>标签</th>
              <th>存入时间</th>
              <th class="w-actions">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in items" :key="item.doc_id" :class="{ selected: selected.has(item.doc_id) }">
              <td>
                <input
                  type="checkbox"
                  :checked="selected.has(item.doc_id)"
                  :data-doc-id="item.doc_id"
                  @change="toggleSelect(item.doc_id)"
                />
              </td>
              <td>
                <button type="button" class="gallery-thumb-small" @click="openDetail(item)">
                  <AuthedImage :src="thumbUrl(item)" :alt="itemTitle(item)" loading="lazy" />
                </button>
              </td>
              <td>
                <div class="gallery-card-title">{{ itemTitle(item) }}</div>
                <div v-if="item.note" class="gallery-card-note">{{ item.note }}</div>
              </td>
              <td>{{ item.album_name || '未整理' }}</td>
              <td>
                <span v-for="name in tagNames(item)" :key="name" class="gallery-chip">{{ name }}</span>
              </td>
              <td>{{ formatDate(item.created_at) }}</td>
              <td class="gallery-cell-actions">
                <button type="button" class="gallery-mini" @click="openDetail(item)">编辑</button>
                <button
                  type="button"
                  class="gallery-mini danger"
                  :disabled="deletingId === item.doc_id"
                  @click="removeItem(item)"
                >删除</button>
              </td>
            </tr>
          </tbody>
        </table>

        <div
          v-else-if="tab === 'items'"
          class="gallery-empty"
          data-testid="gallery-empty"
        >
          <template v-if="isFiltered">
            没有符合条件的照片。换个关键词，或清除筛选再看看。
          </template>
          <template v-else>
            图库还是空的。点右上角「上传图片」，或在聊天里的图片上点「存入图库」。
          </template>
        </div>

        <!-- 最近删除 -->
        <template v-else>
          <div
            v-if="!trash || !trash.items.length"
            class="gallery-empty"
            data-testid="gallery-trash-empty"
          >
            最近删除是空的。删掉的照片会在这里保留 {{ trash?.retention_days ?? 30 }} 天，可随时恢复。
          </div>
          <div v-else class="gallery-trash-list">
            <div class="gallery-trash-note">
              这里的照片保留 {{ trash.retention_days }} 天，原件存放在回收目录（data/knowledge_trash/gallery/）；
              到期自动清理，清空会永久删除照片、索引与原件并释放空间，不可恢复。
            </div>
            <article v-for="item in trash.items" :key="item.doc_id" class="gallery-trash-row">
              <div class="gallery-thumb-small">
                <AuthedImage :src="thumbUrl(item, true)" :alt="itemTitle(item)" loading="lazy" />
              </div>
              <div class="gallery-trash-main">
                <div class="gallery-card-title">{{ itemTitle(item) }}</div>
                <div class="gallery-card-meta">
                  <span>删除于 {{ formatDate(item.deleted_at) }}</span>
                  <span v-if="daysLeft(item.expires_at) !== null">
                    还剩 {{ daysLeft(item.expires_at) }} 天
                  </span>
                </div>
              </div>
              <button
                type="button"
                class="btn-sm"
                :disabled="restoringId === item.doc_id"
                data-testid="gallery-trash-restore"
                @click="restoreFromTrash(item)"
              >{{ restoringId === item.doc_id ? '恢复中…' : '恢复' }}</button>
            </article>
          </div>
        </template>

        <div v-if="tab === 'items' && nextCursor && !loading" class="gallery-more">
          <button type="button" class="btn-sm" @click="loadItems(false)">加载更多</button>
        </div>
        <div v-if="tab === 'trash' && trash?.next_cursor && !loading" class="gallery-more">
          <button type="button" class="btn-sm" @click="loadTrash(false)">加载更多</button>
        </div>
      </main>
    </div>

    <!-- 条目详情/编辑抽屉 -->
    <div v-if="detailItem" class="gallery-detail" role="dialog" aria-modal="true" data-testid="gallery-detail">
      <div class="gallery-detail-card">
        <div class="gallery-detail-head">
          <div class="text-sm font-semibold">照片详情</div>
          <button type="button" class="btn-sm" @click="closeDetail">关闭</button>
        </div>
        <div class="gallery-detail-body">
          <div class="gallery-detail-preview">
            <AuthedImage :src="originalUrl(detailItem)" :alt="itemTitle(detailItem)" />
          </div>
          <div class="gallery-detail-fields">
            <label class="gallery-field">
              <span>标题</span>
              <input v-model="detailTitle" class="gallery-input" data-testid="gallery-detail-title" />
            </label>
            <label class="gallery-field">
              <span>备注（会被 AI 与搜索看到）</span>
              <textarea
                v-model="detailNote"
                class="gallery-input"
                rows="4"
                data-testid="gallery-detail-note"
              ></textarea>
            </label>
            <label class="gallery-field">
              <span>相册（一张图只属于一个相册）</span>
              <select v-model="detailAlbum" class="gallery-input">
                <option value="">未整理</option>
                <option v-for="album in albums" :key="album.album_id" :value="album.album_id">
                  {{ album.name }}
                </option>
              </select>
            </label>
            <label class="gallery-field">
              <span>标签（逗号分隔，可多选）</span>
              <input v-model="detailTags" class="gallery-input" data-testid="gallery-detail-tags" />
            </label>
            <div v-if="detailItem.caption_preview || detailItem.caption_pending" class="gallery-detail-caption">
              <div class="gallery-detail-caption-title">画面描述（AI 生成，用于检索）</div>
              <p v-if="detailItem.caption_preview">{{ detailItem.caption_preview }}</p>
              <template v-else>
                <p>暂未生成画面描述，可先用标题、标签、备注、文件名搜索。</p>
                <button
                  type="button"
                  class="btn-sm"
                  :disabled="captionDetailBusy"
                  data-testid="gallery-detail-gen-caption"
                  @click="generateDetailCaption"
                >{{ captionDetailBusy ? '正在生成…' : '生成画面描述' }}</button>
              </template>
            </div>
            <div class="gallery-detail-meta">
              <span>{{ detailItem.width }}×{{ detailItem.height }}</span>
              <span>{{ formatBytes(detailItem.size) }}</span>
              <span>{{ detailItem.filename }}</span>
            </div>
            <ErrorBanner v-if="detailError" :message="detailError" />
          </div>
        </div>
        <div class="gallery-detail-actions">
          <button
            type="button"
            class="btn-sm is-danger"
            :disabled="deletingId === detailItem.doc_id"
            @click="removeItem(detailItem); closeDetail()"
          >移到最近删除</button>
          <button
            type="button"
            class="btn-sm primary"
            :disabled="detailSaving"
            data-testid="gallery-detail-save"
            @click="saveDetail"
          >{{ detailSaving ? '保存中…' : '保存' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* A9b：新界面用 A 方案（深梅紫 + 暖珊瑚）专档；既有页面 token 不动。 */
.gallery-page {
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: 100%;
}
.gallery-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}
.gallery-header-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}
.gallery-ai-chip {
  font-size: 12px;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
}
.gallery-ai-chip.on {
  border-color: var(--accent-warm-ink);
  color: var(--accent-warm-ink);
  background: color-mix(in srgb, var(--accent-warm) 12%, transparent);
}
.gallery-upload {
  position: relative;
  overflow: hidden;
  cursor: pointer;
  white-space: nowrap;
  background: linear-gradient(135deg, var(--accent-warm), var(--accent-warm-dim));
  color: var(--plum-deep);
  border-color: transparent;
  font-weight: 600;
}
.gallery-upload.disabled {
  opacity: 0.6;
  cursor: default;
}
.gallery-upload input {
  position: absolute;
  inset: 0;
  opacity: 0;
  cursor: pointer;
}
.gallery-layout {
  display: flex;
  gap: 16px;
  padding: 0 24px 24px;
  min-height: 0;
  flex: 1;
}
.gallery-side {
  width: 250px;
  flex: 0 0 250px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  overflow: auto;
}
.gallery-side-block {
  border: 1px solid var(--card-border);
  border-radius: var(--radius-md);
  background: var(--plum-surface);
  padding: 12px;
}
.gallery-side-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-bright);
  margin-bottom: 8px;
}
.gallery-side-row {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 5px 6px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--text);
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}
.gallery-side-row:hover {
  background: var(--hover-wash);
}
.gallery-side-row.active {
  background: color-mix(in srgb, var(--accent-warm) 16%, transparent);
  color: var(--text-hi);
}
.gallery-side-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.gallery-side-count {
  font-size: 11px;
  color: var(--text-dim);
}
.gallery-side-tools {
  display: none;
  gap: 2px;
}
.gallery-side-row:hover .gallery-side-tools {
  display: inline-flex;
}
.gallery-mini {
  border: 1px solid var(--border-soft);
  background: transparent;
  color: var(--text-dim);
  border-radius: 5px;
  font-size: 11px;
  padding: 1px 5px;
  cursor: pointer;
}
.gallery-mini:hover,
.gallery-mini.active {
  color: var(--text-hi);
  border-color: var(--accent-warm-ink);
}
.gallery-mini.danger:hover {
  color: var(--danger);
  border-color: var(--danger);
}
.gallery-side-add {
  display: flex;
  gap: 6px;
  margin-top: 8px;
}
.gallery-inline-input {
  min-width: 0;
  flex: 1;
  padding: 3px 6px;
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  background: var(--input-bg);
  color: var(--text);
  font-size: 12px;
}
.gallery-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.gallery-tag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  background: transparent;
  color: var(--text);
  font-size: 11px;
  cursor: pointer;
}
.gallery-tag.active {
  border-color: var(--accent-warm-ink);
  color: var(--accent-warm-ink);
}
.gallery-tag-count {
  color: var(--text-dim);
}
.gallery-tag-tools {
  display: none;
  gap: 2px;
}
.gallery-tag:hover .gallery-tag-tools {
  display: inline-flex;
}
.gallery-confirm {
  margin-top: 8px;
  padding: 8px;
  border: 1px solid var(--warn);
  border-radius: 6px;
  font-size: 11px;
  color: var(--warn);
  line-height: 1.6;
}
.gallery-confirm-actions {
  display: flex;
  gap: 6px;
  margin-top: 6px;
}
.gallery-storage-row {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 11px;
  color: var(--text);
  padding: 2px 0;
}
.gallery-storage-row.dim {
  color: var(--text-dim);
}
.gallery-index-line {
  display: flex;
  gap: 6px;
  margin-bottom: 4px;
}
.gallery-index-state {
  font-size: 11px;
  padding: 1px 8px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
}
.gallery-index-state.ready {
  color: var(--success);
  border-color: var(--success);
}
.gallery-index-state.partial,
.gallery-index-state.indexing {
  color: var(--warn);
  border-color: var(--warn);
}
.gallery-index-state.error {
  color: var(--danger);
  border-color: var(--danger);
}
.gallery-ai-note {
  margin-top: 8px;
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-dim);
}
.gallery-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  overflow: auto;
}
.gallery-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.gallery-tabs {
  display: inline-flex;
  gap: 4px;
}
.gallery-tab {
  border: 1px solid var(--border-soft);
  background: transparent;
  color: var(--text-dim);
  border-radius: 999px;
  padding: 3px 12px;
  font-size: 12px;
  cursor: pointer;
}
.gallery-tab.active {
  color: var(--text-hi);
  border-color: var(--accent-warm-ink);
  background: color-mix(in srgb, var(--accent-warm) 14%, transparent);
}
.gallery-search {
  flex: 1;
  min-width: 160px;
  padding: 5px 10px;
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  background: var(--input-bg);
  color: var(--text);
  font-size: 12px;
}
.gallery-layout-switch {
  display: inline-flex;
  gap: 4px;
}
.gallery-filter-hint {
  font-size: 11px;
  color: var(--text-dim);
  display: flex;
  align-items: center;
  gap: 6px;
}
.gallery-batch {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 10px;
  border: 1px solid var(--accent-warm);
  border-radius: 8px;
  background: color-mix(in srgb, var(--accent-warm) 10%, transparent);
  font-size: 12px;
}
.gallery-batch-count {
  color: var(--accent-warm-ink);
  font-weight: 600;
}
.gallery-notice {
  font-size: 12px;
  color: var(--success);
}
.gallery-failures {
  margin: 0;
  padding-left: 18px;
  font-size: 11px;
  color: var(--warn);
  line-height: 1.7;
}
.gallery-state,
.gallery-empty {
  padding: 40px 16px;
  text-align: center;
  font-size: 12px;
  color: var(--text-dim);
  border: 1px dashed var(--border-soft);
  border-radius: var(--radius-md);
}
.gallery-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
  gap: 12px;
}
.gallery-card {
  position: relative;
  border: 1px solid var(--card-border);
  border-radius: var(--radius-md);
  overflow: hidden;
  background: var(--plum-surface);
  display: flex;
  flex-direction: column;
}
.gallery-card.selected {
  border-color: var(--accent-warm-ink);
  box-shadow: 0 0 0 1px var(--accent-warm) inset;
}
.gallery-thumb {
  position: relative;
  aspect-ratio: 1 / 1;
  overflow: hidden;
  cursor: zoom-in;
  background: var(--bg-1);
}
.gallery-thumb :deep(img) {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.gallery-dims {
  position: absolute;
  right: 6px;
  bottom: 6px;
  font-size: 10px;
  padding: 1px 5px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--plum-deep) 72%, transparent);
  color: var(--text-hi);
}
.gallery-check {
  position: absolute;
  top: 6px;
  left: 6px;
  padding: 2px 4px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--plum-deep) 60%, transparent);
  line-height: 0;
}
.gallery-card-body {
  padding: 8px 9px 9px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.gallery-card-title {
  font-size: 12px;
  color: var(--text-hi);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.gallery-card-note {
  font-size: 11px;
  color: var(--text-dim);
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.gallery-card-meta {
  display: flex;
  justify-content: space-between;
  gap: 6px;
  font-size: 10px;
  color: var(--text-dim);
}
.gallery-card-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.gallery-chip {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
  margin-right: 4px;
}
.gallery-card-actions {
  display: flex;
  gap: 6px;
  justify-content: flex-end;
  margin-top: 2px;
}
.gallery-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.gallery-table th,
.gallery-table td {
  text-align: left;
  padding: 6px 8px;
  border-bottom: 1px solid var(--border-dim);
  vertical-align: middle;
}
.gallery-table th {
  color: var(--text-dim);
  font-weight: 500;
}
.gallery-table tr.selected {
  background: color-mix(in srgb, var(--accent-warm) 8%, transparent);
}
.gallery-table .w-check {
  width: 28px;
}
.gallery-table .w-actions {
  width: 92px;
}
.gallery-thumb-small {
  display: block;
  width: 56px;
  height: 56px;
  border: 0;
  padding: 0;
  border-radius: 6px;
  overflow: hidden;
  background: var(--bg-1);
  cursor: zoom-in;
}
.gallery-thumb-small :deep(img) {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.gallery-cell-actions {
  white-space: nowrap;
}
.gallery-trash-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.gallery-trash-note {
  font-size: 11px;
  color: var(--text-dim);
}
.gallery-trash-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px;
  border: 1px solid var(--card-border);
  border-radius: var(--radius-sm);
  background: var(--plum-surface);
}
.gallery-trash-main {
  flex: 1;
  min-width: 0;
}
.gallery-more {
  display: flex;
  justify-content: center;
  padding: 8px 0;
}
.btn-sm.is-danger {
  border-color: var(--danger);
  color: var(--danger);
}
.btn-sm.primary {
  border-color: transparent;
  background: linear-gradient(135deg, var(--accent-warm), var(--accent-warm-dim));
  color: var(--plum-deep);
  font-weight: 600;
}
.gallery-detail {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: grid;
  place-items: center;
  padding: 24px;
  background: color-mix(in srgb, var(--bg-0) 70%, transparent);
  backdrop-filter: blur(4px);
}
.gallery-detail-card {
  width: min(860px, 100%);
  max-height: 86vh;
  overflow: auto;
  border: 1px solid var(--card-border);
  border-radius: var(--radius-lg);
  background: var(--card-bg);
  box-shadow: var(--popover-shadow, var(--glass-shadow));
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.gallery-detail-head,
.gallery-detail-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.gallery-detail-body {
  display: flex;
  gap: 16px;
  align-items: flex-start;
}
.gallery-detail-preview {
  flex: 0 0 320px;
  max-height: 420px;
  overflow: hidden;
  border-radius: var(--radius-sm);
  background: var(--bg-1);
}
.gallery-detail-preview :deep(img) {
  width: 100%;
  height: auto;
  display: block;
}
.gallery-detail-fields {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.gallery-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 11px;
  color: var(--text-dim);
}
.gallery-input {
  padding: 5px 8px;
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  background: var(--input-bg);
  color: var(--text);
  font-size: 12px;
}
.gallery-detail-caption {
  font-size: 11px;
  color: var(--text-dim);
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  padding: 8px;
}
.gallery-detail-caption-title {
  color: var(--text);
  margin-bottom: 4px;
}
.gallery-detail-caption p {
  margin: 0;
  line-height: 1.7;
  max-height: 120px;
  overflow: auto;
}
.gallery-detail-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  font-size: 10px;
  color: var(--text-dim);
}
</style>
