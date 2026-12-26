/**
 * stores/gallery ——安卓端图库状态（条目、过滤、相册/标签、最近删除、导入队列）。
 *
 * 设计取舍：
 * - 单例 reactive store：图库层与对话页（「存入图库」后的刷新）共用同一份状态；
 * - 导入队列独立于界面：面板收起后继续上传，逐张状态可重试；
 * - 失败口径统一走 `gallery/format`（全部失败 / 部分失败不得说成成功）；
 * - 只调用 A9a 冻结端点，不加本地“伪端点”（见 api/gallery.ts 文件头）。
 */
import { computed, reactive } from 'vue'
import { Preferences } from '@capacitor/preferences'

import { ApiError } from '../api/client'
import {
  GALLERY_LIBRARY,
  batchGalleryItems,
  createGalleryAlbum,
  createGalleryTag,
  deleteGalleryAlbum,
  deleteGalleryTag,
  generateGalleryItemCaption,
  getGalleryLibrary,
  getGalleryRetentionDays,
  getGalleryStorage,
  listGalleryAlbums,
  listGalleryItems,
  listGalleryTags,
  listGalleryTrash,
  purgeGalleryTrash,
  restoreGalleryItem,
  searchGalleryItems,
  trashGalleryItem,
  updateGalleryItem,
  uploadGalleryImage,
} from '../api/gallery'
import type { BatchResult, GalleryAlbum, GalleryItem, GalleryPage, GalleryStorage, GalleryTag } from '../api/gallery'
import {
  MAX_IMAGE_TEXT,
  UNSUPPORTED_MEDIA_TEXT,
  formatBatchOutcome,
  formatBytes,
  itemLabel,
  validateImportFile,
} from '../gallery/format'
import type { BatchOutcome } from '../gallery/format'

export type GalleryViewMode = 'grid' | 'list'
export type ImportState = 'queued' | 'uploading' | 'done' | 'duplicate' | 'failed'

export interface ImportTask {
  id: string
  file: File
  name: string
  size: number
  state: ImportState
  error: string
  attempts: number
  albumId?: string
  tags?: string[]
}

export interface GalleryState {
  /** 图库层是否打开（由 App.vue 控制）。 */
  open: boolean
  viewMode: GalleryViewMode
  items: GalleryItem[]
  cursor: string | null
  loading: boolean
  loadingMore: boolean
  error: string
  albums: GalleryAlbum[]
  tags: GalleryTag[]
  albumFilter: string
  /** 只看「未整理」（无相册），与 `albumFilter` 互斥。 */
  unfiledFilter: boolean
  tagFilter: string
  /** 已应用的关键词（输入框的原始值在组件里做防抖）；非空时走搜索端点。 */
  keyword: string
  /** 搜索命中总数（服务端 `total`；列表模式为 null）。 */
  searchTotal: number | null
  storage: GalleryStorage | null
  /** 图库的 AI 访问状态（只读展示，开关在电脑端）。 */
  aiAccess: boolean | null
  indexState: string
  selectionMode: boolean
  selected: string[]
  batchBusy: boolean
  notice: string
  failures: string[]
  trashItems: GalleryItem[]
  trashCursor: string | null
  trashLoading: boolean
  retentionDays: number
  imports: ImportTask[]
}

const PAGE_SIZE = 60
const UPLOAD_CONCURRENCY = 2
const VIEW_MODE_KEY = 'mobile.gallery.viewMode'

export const gallery = reactive<GalleryState>({
  open: false,
  viewMode: 'grid',
  items: [],
  cursor: null,
  loading: false,
  loadingMore: false,
  error: '',
  albums: [],
  tags: [],
  albumFilter: '',
  unfiledFilter: false,
  tagFilter: '',
  keyword: '',
  searchTotal: null,
  storage: null,
  aiAccess: null,
  indexState: '',
  selectionMode: false,
  selected: [],
  batchBusy: false,
  notice: '',
  failures: [],
  trashItems: [],
  trashCursor: null,
  trashLoading: false,
  retentionDays: 30,
  imports: [],
})

let loadEpoch = 0
let importSeq = 0
let uploadsInFlight = 0

export const importSummary = computed(() => {
  const total = gallery.imports.length
  const done = gallery.imports.filter(
    (task) => task.state === 'done' || task.state === 'duplicate').length
  const failed = gallery.imports.filter((task) => task.state === 'failed').length
  const active = gallery.imports.filter(
    (task) => task.state === 'queued' || task.state === 'uploading').length
  return { total, done, failed, active }
})

export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 415) return UNSUPPORTED_MEDIA_TEXT
    if (error.status === 413) return MAX_IMAGE_TEXT
    if (error.detail) return error.detail
    return error.message
  }
  if (error instanceof Error) return error.message
  return String(error)
}

// ── 列表与元信息 ──

/** 读取服务端真实保留天数（进入图库/元信息刷新时）；失败保留当前值。 */
export async function refreshRetentionDays(): Promise<number> {
  const days = await getGalleryRetentionDays().catch(() => null)
  if (days) gallery.retentionDays = days
  return Number(gallery.retentionDays || 30)
}

/** 当前过滤条件下的一页：有关键词走搜索（相关度排序），否则走列表（时间倒序）。 */
async function fetchPage(cursor: string | null): Promise<GalleryPage & { total?: number }> {
  const options = {
    album_id: gallery.unfiledFilter ? undefined : (gallery.albumFilter || undefined),
    unfiled: gallery.unfiledFilter || undefined,
    tag: gallery.tagFilter || undefined,
    limit: PAGE_SIZE,
    cursor,
  }
  if (gallery.keyword) {
    return searchGalleryItems(GALLERY_LIBRARY, gallery.keyword, options)
  }
  return listGalleryItems(GALLERY_LIBRARY, options)
}

export async function refreshAll(): Promise<void> {
  const epoch = ++loadEpoch
  gallery.loading = true
  gallery.error = ''
  try {
    const [page, albumBody, tagBody, storageBody, meta, retention] = await Promise.all([
      fetchPage(null),
      // 元信息失败不应把已拿到的照片列表一起清空：各自降级
      listGalleryAlbums().catch(() => null),
      listGalleryTags().catch(() => null),
      getGalleryStorage().catch(() => null),
      getGalleryLibrary().catch(() => null),
      getGalleryRetentionDays().catch(() => null),
    ])
    if (epoch !== loadEpoch) return
    gallery.items = page.items || []
    gallery.cursor = page.next_cursor ?? null
    gallery.searchTotal = gallery.keyword && typeof page.total === 'number'
      ? page.total
      : null
    if (albumBody) gallery.albums = albumBody.albums || []
    if (tagBody) gallery.tags = tagBody.tags || []
    if (storageBody) gallery.storage = storageBody
    if (retention) gallery.retentionDays = retention
    if (meta) {
      gallery.aiAccess = Boolean(meta.ai_access)
      gallery.indexState = String(meta.index?.state || '')
    }
  } catch (error) {
    if (epoch === loadEpoch) gallery.error = describeError(error)
  } finally {
    if (epoch === loadEpoch) gallery.loading = false
  }
}

/** 只刷新相册/标签/占用/库元信息（导入完成、批量后调用，不动当前列表）。 */
export async function refreshMeta(): Promise<void> {
  try {
    const [albumBody, tagBody, storageBody, meta, retention] = await Promise.all([
      listGalleryAlbums(),
      listGalleryTags(),
      getGalleryStorage(),
      getGalleryLibrary().catch(() => null),
      getGalleryRetentionDays().catch(() => null),
    ])
    gallery.albums = albumBody.albums || []
    gallery.tags = tagBody.tags || []
    gallery.storage = storageBody
    if (retention) gallery.retentionDays = retention
    if (meta) {
      gallery.aiAccess = Boolean(meta.ai_access)
      gallery.indexState = String(meta.index?.state || '')
    }
  } catch {
    /* 元信息刷新失败不覆盖列表，也不清空已有计数 */
  }
}

export async function loadItems(reset = true): Promise<void> {
  if (reset) {
    gallery.items = []
    gallery.cursor = null
    gallery.searchTotal = null
    gallery.selected = []
    gallery.loading = true
  } else {
    if (!gallery.cursor || gallery.loadingMore) return
    gallery.loadingMore = true
  }
  gallery.error = ''
  const epoch = ++loadEpoch
  try {
    const page = await fetchPage(reset ? null : gallery.cursor)
    if (epoch !== loadEpoch) return
    gallery.items = reset ? (page.items || []) : [...gallery.items, ...(page.items || [])]
    gallery.cursor = page.next_cursor ?? null
    if (gallery.keyword && typeof page.total === 'number') {
      gallery.searchTotal = page.total
    }
  } catch (error) {
    if (epoch === loadEpoch) gallery.error = describeError(error)
  } finally {
    if (epoch === loadEpoch) {
      gallery.loading = false
      gallery.loadingMore = false
    }
  }
}

export async function loadMore(): Promise<void> {
  await loadItems(false)
}

export async function applyKeyword(keyword: string): Promise<void> {
  gallery.keyword = keyword.trim()
  await loadItems(true)
}

export async function setAlbumFilter(albumId: string): Promise<void> {
  gallery.albumFilter = albumId
  gallery.unfiledFilter = false
  await loadItems(true)
}

/** 只看「未整理」（无相册）；与具体相册筛选互斥，切换回到第一页。 */
export async function setUnfiledFilter(enabled: boolean): Promise<void> {
  gallery.unfiledFilter = enabled
  if (enabled) gallery.albumFilter = ''
  await loadItems(true)
}

export async function setTagFilter(tagName: string): Promise<void> {
  gallery.tagFilter = tagName
  await loadItems(true)
}

export function clearFilters(): void {
  gallery.albumFilter = ''
  gallery.unfiledFilter = false
  gallery.tagFilter = ''
  gallery.keyword = ''
  gallery.searchTotal = null
  void loadItems(true)
}

export function setViewMode(mode: GalleryViewMode): void {
  gallery.viewMode = mode
  void Preferences.set({ key: VIEW_MODE_KEY, value: mode }).catch(() => {
    /* 存储不可用：本次会话内仍然生效 */
  })
}

/** 网格/列表是纯展示偏好，跟着设备走（不跟服务器分区）。 */
export async function restoreViewMode(): Promise<void> {
  try {
    const result = await Preferences.get({ key: VIEW_MODE_KEY })
    if (result.value === 'grid' || result.value === 'list') gallery.viewMode = result.value
  } catch {
    /* 读不到就用默认网格 */
  }
}

export function dismissNotice(): void {
  gallery.notice = ''
  gallery.failures = []
}

// ── 选择与批量 ──

export function toggleSelectionMode(force?: boolean): void {
  gallery.selectionMode = force ?? !gallery.selectionMode
  if (!gallery.selectionMode) gallery.selected = []
}

export function toggleSelected(docId: string): void {
  const index = gallery.selected.indexOf(docId)
  if (index >= 0) gallery.selected = gallery.selected.filter((id) => id !== docId)
  else gallery.selected = [...gallery.selected, docId]
}

export function selectAllVisible(): void {
  gallery.selected = gallery.items.map((item) => item.doc_id)
}

export function clearSelection(): void {
  gallery.selected = []
}

export function isSelected(docId: string): boolean {
  return gallery.selected.includes(docId)
}

export interface BatchRequest {
  action: 'delete' | 'add_tags' | 'set_album'
  docIds: string[]
  albumId?: string | null
  tags?: string[]
}

export async function runBatch(request: BatchRequest): Promise<BatchOutcome | null> {
  if (!request.docIds.length || gallery.batchBusy) return null
  gallery.batchBusy = true
  gallery.error = ''
  gallery.failures = []
  const labels = new Map(gallery.items.map((item) => [item.doc_id, itemLabel(item)]))
  try {
    const result: BatchResult = await batchGalleryItems({
      action: request.action,
      doc_ids: request.docIds,
      ...(request.action === 'set_album' ? { album_id: request.albumId ?? null } : {}),
      ...(request.action === 'add_tags' ? { tags: request.tags ?? [] } : {}),
    })
    const outcome = formatBatchOutcome(result, (docId) => labels.get(docId) || docId)
    gallery.notice = outcome.text
    gallery.failures = outcome.failures
    gallery.selected = []
    gallery.selectionMode = false
    if (request.action === 'delete') {
      const failed = new Set((result.failed || []).map((entry) => entry.doc_id))
      gallery.items = gallery.items.filter((item) => failed.has(item.doc_id))
    } else {
      await loadItems(true)
    }
    await refreshMeta()
    return outcome
  } catch (error) {
    gallery.error = describeError(error)
    return null
  } finally {
    gallery.batchBusy = false
  }
}

// ── 单条编辑与删除 ──

export interface SaveResult {
  ok: boolean
  error: string
}

export interface CaptionGenerateResult extends SaveResult {
  item?: GalleryItem
  done?: number
  total?: number
}

/** 单张补生成画面描述：成功同步更新当前列表对应条目，失败原因原样返回。 */
export async function generateCaptionForItem(docId: string): Promise<CaptionGenerateResult> {
  try {
    const updated = await generateGalleryItemCaption(docId)
    gallery.items = gallery.items.map((item) => (item.doc_id === docId ? updated : item))
    return { ok: true, error: '', item: updated }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

/**
 * 为当前列表里标记「描述待生成」（caption_pending=true）的照片逐张补生成描述。
 * 遇第一张失败立即中止（例如未配置看图模型时第一张就报 503，不连刷请求）。
 */
export async function generateMissingCaptions(): Promise<CaptionGenerateResult> {
  const targets = gallery.items.filter((item) => item.caption_pending === true)
  let done = 0
  for (const target of targets) {
    try {
      const updated = await generateGalleryItemCaption(target.doc_id)
      gallery.items = gallery.items.map((item) =>
        (item.doc_id === updated.doc_id ? updated : item))
      done += 1
    } catch (error) {
      return { ok: false, error: describeError(error), done, total: targets.length }
    }
  }
  return { ok: true, error: '', done, total: targets.length }
}

export async function saveItem(
  docId: string,
  payload: { title?: string; note?: string; album_id?: string | null; tags?: string[] },
): Promise<SaveResult> {
  try {
    const updated = await updateGalleryItem(docId, payload)
    gallery.items = gallery.items.map((item) => (item.doc_id === docId ? updated : item))
    void refreshMeta()
    return { ok: true, error: '' }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

export async function deleteItem(docId: string): Promise<SaveResult> {
  try {
    await trashGalleryItem(docId)
    gallery.items = gallery.items.filter((item) => item.doc_id !== docId)
    const days = await refreshRetentionDays()
    gallery.notice = `已移入最近删除，${days} 天内可以恢复`
    gallery.failures = []
    void refreshMeta()
    return { ok: true, error: '' }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

// ── 相册与标签 ──

export async function addAlbum(name: string): Promise<SaveResult> {
  const text = name.trim()
  if (!text) return { ok: false, error: '相册名不能为空' }
  try {
    await createGalleryAlbum(text)
    await refreshMeta()
    return { ok: true, error: '' }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

export async function removeAlbum(albumId: string): Promise<SaveResult> {
  try {
    const result = await deleteGalleryAlbum(albumId)
    if (gallery.albumFilter === albumId) gallery.albumFilter = ''
    gallery.notice = `相册已删除，${result.items_unfiled} 张照片回到「未整理」（照片没有被删）`
    gallery.failures = []
    await refreshAll()
    return { ok: true, error: '' }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

export async function addTag(name: string): Promise<SaveResult> {
  const text = name.trim()
  if (!text) return { ok: false, error: '标签名不能为空' }
  try {
    await createGalleryTag(text)
    await refreshMeta()
    return { ok: true, error: '' }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

export async function removeTag(tagId: string, name: string): Promise<SaveResult> {
  try {
    const result = await deleteGalleryTag(tagId)
    if (gallery.tagFilter === name) gallery.tagFilter = ''
    gallery.notice = `标签已删除，${result.items_untagged} 张照片只被解除标签（照片没有被删）`
    gallery.failures = []
    await refreshAll()
    return { ok: true, error: '' }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

// ── 最近删除 ──

export async function loadTrash(reset = true): Promise<void> {
  if (reset) {
    gallery.trashItems = []
    gallery.trashCursor = null
    gallery.trashLoading = true
  }
  try {
    const page = await listGalleryTrash({ limit: PAGE_SIZE, cursor: reset ? null : gallery.trashCursor })
    gallery.trashItems = reset ? (page.items || []) : [...gallery.trashItems, ...(page.items || [])]
    gallery.trashCursor = page.next_cursor ?? null
    gallery.retentionDays = Number(page.retention_days || 30)
    if (Number(page.purged_expired || 0) > 0) {
      gallery.notice = `有 ${page.purged_expired} 张到期照片已自动清理`
      gallery.failures = []
    }
  } catch (error) {
    gallery.error = describeError(error)
  } finally {
    gallery.trashLoading = false
  }
}

export async function loadMoreTrash(): Promise<void> {
  if (!gallery.trashCursor || gallery.trashLoading) return
  await loadTrash(false)
}

export async function restoreTrashItem(docId: string): Promise<SaveResult> {
  try {
    await restoreGalleryItem(docId)
    gallery.trashItems = gallery.trashItems.filter((item) => item.doc_id !== docId)
    gallery.notice = '照片已恢复（索引会在后台补齐）'
    gallery.failures = []
    void refreshMeta()
    return { ok: true, error: '' }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

export async function purgeTrash(): Promise<SaveResult> {
  try {
    const result = await purgeGalleryTrash()
    gallery.trashItems = []
    gallery.trashCursor = null
    gallery.notice = `最近删除已清空：永久删除 ${Number(result.documents_removed
      ?? result.purged ?? 0)} 张照片，释放 ${formatBytes(Number(result.bytes_freed || 0))}`
    gallery.failures = []
    await refreshMeta()
    return { ok: true, error: '' }
  } catch (error) {
    return { ok: false, error: describeError(error) }
  }
}

// ── 导入队列 ──

/** 入队：非法文件直接标失败（不占并发、不发请求），其余按序上传。 */
export function enqueueFiles(
  files: File[],
  options?: { albumId?: string; tags?: string[] },
): void {
  if (!files.length) return
  // 上一批已经全部结束：先把旧记录收走，避免本次结果把上一批也算进去
  const busy = gallery.imports.some(
    (task) => task.state === 'queued' || task.state === 'uploading')
  if (!busy && gallery.imports.length) gallery.imports = []
  const tasks: ImportTask[] = files.map((file) => {
    importSeq += 1
    const reason = validateImportFile(file)
    return {
      id: `imp-${importSeq}`,
      file,
      name: file.name || 'image.jpg',
      size: Number(file.size || 0),
      state: reason ? 'failed' : 'queued',
      error: reason,
      attempts: 0,
      ...(options?.albumId ? { albumId: options.albumId } : {}),
      ...(options?.tags?.length ? { tags: options.tags } : {}),
    }
  })
  gallery.imports = [...tasks, ...gallery.imports].slice(0, 200)
  if (gallery.notice.startsWith('已存入') || gallery.notice.startsWith('这次没有')) {
    gallery.notice = ''
  }
  gallery.failures = []
  void pumpImports()
}

export function retryImport(taskId: string): void {
  const task = gallery.imports.find((entry) => entry.id === taskId)
  if (!task || task.state === 'uploading') return
  gallery.failures = gallery.failures.filter(
    (line) => !line.startsWith(`${task.name}：`))
  task.state = 'queued'
  task.error = ''
  void pumpImports()
}

export function removeImport(taskId: string): void {
  const task = gallery.imports.find((entry) => entry.id === taskId)
  if (task?.state === 'uploading') return
  gallery.imports = gallery.imports.filter((entry) => entry.id !== taskId)
}

export function clearFinishedImports(): void {
  gallery.imports = gallery.imports.filter(
    (task) => task.state === 'queued' || task.state === 'uploading')
}

/** 导入面板是否还有未完成/需要处理的条目（重复也算已完成）。 */
export function hasImportActivity(): boolean {
  return gallery.imports.some(
    (task) => task.state !== 'done' && task.state !== 'duplicate')
}

async function pumpImports(): Promise<void> {
  if (uploadsInFlight >= UPLOAD_CONCURRENCY) return
  const next = gallery.imports.find((task) => task.state === 'queued')
  if (!next) {
    if (uploadsInFlight === 0) finishImportBatch()
    return
  }
  uploadsInFlight += 1
  next.state = 'uploading'
  next.attempts += 1
  const unfiltered = !gallery.albumFilter && !gallery.unfiledFilter
    && !gallery.tagFilter && !gallery.keyword
  try {
    const item = await uploadGalleryImage(next.file, {
      ...(next.albumId ? { albumId: next.albumId } : {}),
      ...(next.tags?.length ? { tags: next.tags } : {}),
    })
    next.state = 'done'
    next.error = ''
    if (unfiltered && item?.doc_id && !gallery.items.some((entry) => entry.doc_id === item.doc_id)) {
      gallery.items = [item, ...gallery.items]
    }
  } catch (error) {
    if (error instanceof ApiError && (error.code === 'item_exists' || error.status === 409)) {
      next.state = 'duplicate'
      next.error = ''
    } else {
      next.state = 'failed'
      next.error = describeError(error)
    }
  } finally {
    uploadsInFlight -= 1
    void pumpImports()
  }
}

function finishImportBatch(): void {
  if (!gallery.imports.length) return
  const total = gallery.imports.length
  const done = gallery.imports.filter(
    (task) => task.state === 'done' || task.state === 'duplicate').length
  const failed = gallery.imports.filter((task) => task.state === 'failed')
  if (done === 0 && failed.length > 0) {
    gallery.notice = '这次没有图片入库成功，原因见下'
  } else if (failed.length > 0) {
    gallery.notice = `已存入 ${done} 张，${failed.length} 张失败（可逐张重试）`
  } else {
    gallery.notice = `已存入 ${done} 张`
  }
  gallery.failures = failed.map((task) => `${task.name}：${task.error}`)
  if (total > 0 && done + failed.length === total) void refreshMeta()
}

/** 分享进来的图片：直接进同一条队列（调用方负责打开图库）。 */
export function importSharedFiles(files: File[]): void {
  enqueueFiles(files)
}
