/**
 * api/gallery ——安卓端图库调用层（只封装图库端点，不加新端点）。
 *
 * 契约来源：`.agent/docs/notes/design/knowledge-gallery.md` §4.3–§4.6、`.agent/docs/notes/design/knowledge-api.md` §9。
 * 与桌面 `frontend/src/api/knowledge.ts` 同一套路径，裁剪到图库需要的部分：
 * 库元信息（只读 AI 访问/索引状态）、条目、搜索、上传/收藏、批量、相册、标签、最近删除、占用。
 *
 * 一处有意的客户端取舍：单张删除走 `POST .../items/batch`（`action=delete`），语义与
 * `DELETE .../items/{doc_id}` 相同，但不依赖跨域预检对 DELETE 的支持。
 * 搜索走 `GET .../search`（相关度排序 + 游标分页），列表与「未整理」走 `GET .../items`。
 */
import { ApiError, apiRequest, apiUpload } from './client'

export const GALLERY_LIBRARY = 'gallery'

/** 服务端标签既可能是名字，也可能是 `{tag_id,name}`（A9a 实际返回后者）。 */
export type GalleryTagRef = string | { tag_id?: string; name?: string }

export interface GalleryItem {
  doc_id: string
  library_id?: string
  asset_id: string
  album_id?: string | null
  album_name?: string | null
  title?: string | null
  note?: string
  width?: number | null
  height?: number | null
  source?: string
  deleted_at?: string | null
  created_at?: string | null
  updated_at?: string | null
  filename?: string | null
  size?: number
  status?: string
  caption_preview?: string
  /** 画面描述是否待生成（上传解耦后服务端返回；无描述但已生成完成时为 false）。 */
  caption_pending?: boolean
  tags?: GalleryTagRef[]
  url?: string | null
  /** 最近删除列表额外给出的到期时刻。 */
  expires_at?: string | null
}

export interface GalleryPage {
  items: GalleryItem[]
  next_cursor?: string | null
  count: number
}

/** 搜索响应：保留 `query/items/count`，追加 `total` 与 `next_cursor`。 */
export interface GallerySearchPage extends GalleryPage {
  query: string
  total?: number
}

export interface GalleryAlbum {
  album_id: string
  library_id?: string
  name: string
  sort_order?: number
  item_count?: number
  created_at?: string | null
  updated_at?: string | null
}

export interface GalleryTag {
  tag_id: string
  library_id?: string
  name: string
  item_count?: number
  created_at?: string | null
}

export interface GalleryStorage {
  items: number
  bytes: number
  trash_items: number
  trash_bytes: number
  albums: { album_id: string; name: string; items: number; bytes: number }[]
  unfiled: { items: number; bytes: number }
}

export interface TrashPage extends GalleryPage {
  retention_days: number
  purged_expired: number
}

export interface BatchResult {
  action: string
  requested: number
  succeeded: number
  failed: { doc_id: string; error: string }[]
}

export interface GalleryLibraryMeta {
  library_id: string
  name?: string
  type?: string
  status?: string
  ai_access?: boolean
  index?: {
    state?: string
    documents?: number
    vectors?: number
    missing_vectors?: number
    last_indexed_at?: string | null
  }
}

function query(params: Record<string, string | number | null | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    search.set(key, String(value))
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

function libraryPath(libraryId: string): string {
  return `knowledge/libraries/${encodeURIComponent(libraryId)}`
}

/** 图库库元信息（AI 访问是只读展示，开关在电脑端）。 */
export function getGalleryLibrary(libraryId = GALLERY_LIBRARY): Promise<GalleryLibraryMeta> {
  return apiRequest<GalleryLibraryMeta>('GET', libraryPath(libraryId))
}

export function listGalleryItems(
  libraryId: string,
  options?: {
    album_id?: string
    /** 只看「未整理」（无相册）；与 `album_id` 互斥（同时传服务端 400 invalid_filter）。 */
    unfiled?: boolean
    tag?: string
    q?: string
    limit?: number
    cursor?: string | null
  },
): Promise<GalleryPage> {
  return apiRequest<GalleryPage>(
    'GET',
    `${libraryPath(libraryId)}/items${query({
      album_id: options?.album_id,
      unfiled: options?.unfiled ? 1 : undefined,
      tag: options?.tag,
      q: options?.q,
      limit: options?.limit,
      cursor: options?.cursor,
    })}`,
  )
}

/** 图库文本检索（相关度排序 + 游标分页；每条结果带 `match` 命中字段）。 */
export function searchGalleryItems(
  libraryId: string,
  q: string,
  options?: {
    limit?: number
    cursor?: string | null
    album_id?: string
    unfiled?: boolean
    tag?: string
  },
): Promise<GallerySearchPage> {
  return apiRequest<GallerySearchPage>(
    'GET',
    `${libraryPath(libraryId)}/search${query({
      q,
      limit: options?.limit,
      cursor: options?.cursor,
      album_id: options?.album_id,
      unfiled: options?.unfiled ? 1 : undefined,
      tag: options?.tag,
    })}`,
  )
}

export function getGalleryItem(docId: string, libraryId = GALLERY_LIBRARY): Promise<GalleryItem> {
  return apiRequest<GalleryItem>(
    'GET', `${libraryPath(libraryId)}/items/${encodeURIComponent(docId)}`)
}

export function updateGalleryItem(
  docId: string,
  payload: { title?: string; note?: string; album_id?: string | null; tags?: string[] },
  libraryId = GALLERY_LIBRARY,
): Promise<GalleryItem> {
  return apiRequest<GalleryItem>(
    'PATCH', `${libraryPath(libraryId)}/items/${encodeURIComponent(docId)}`, payload)
}

/**
 * 手动补生成画面描述：服务端重读原件调 vision 生成并补向量。
 * 成功 200 返回更新后的条目；未配看图模型 503 vision_unavailable，转写失败 422 caption_empty。
 */
export function generateGalleryItemCaption(
  docId: string,
  libraryId = GALLERY_LIBRARY,
): Promise<GalleryItem> {
  return apiRequest<GalleryItem>(
    'POST', `${libraryPath(libraryId)}/items/${encodeURIComponent(docId)}/caption`)
}

/**
 * 图片入库：multipart（file + 可选标题/备注/相册/标签）。
 * 服务端做画面描述（caption）与文本索引；音视频返回 415 `unsupported_media`。
 */
export function uploadGalleryImage(
  file: File,
  options?: { title?: string; note?: string; albumId?: string; tags?: string[]; libraryId?: string },
  onProgress?: (percent: number) => void,
): Promise<GalleryItem> {
  const form = new FormData()
  form.append('file', file, file.name || 'image.jpg')
  if (options?.title) form.append('title', options.title)
  if (options?.note) form.append('note', options.note)
  if (options?.albumId) form.append('album_id', options.albumId)
  if (options?.tags?.length) form.append('tags', options.tags.join(','))
  const path = `${libraryPath(options?.libraryId ?? GALLERY_LIBRARY)}/images`
  // fetch 的 multipart 没有可移植的上传进度事件；这里给出"已提交/已完成"两档，
  // 队列界面按逐张状态展示进度，不做假百分比。
  onProgress?.(0)
  return apiUpload<GalleryItem>(path, form).finally(() => onProgress?.(100))
}

/** 引用已有资产入图库（聊天图片「存入图库」，不复制字节）。 */
export function referenceGalleryAsset(
  assetId: string,
  libraryId = GALLERY_LIBRARY,
): Promise<GalleryItem> {
  return apiRequest<GalleryItem>(
    'POST', `${libraryPath(libraryId)}/items`, { asset_id: assetId })
}

export function batchGalleryItems(
  payload: {
    action: 'delete' | 'restore' | 'add_tags' | 'remove_tags' | 'set_album'
    doc_ids: string[]
    album_id?: string | null
    tags?: string[]
  },
  libraryId = GALLERY_LIBRARY,
): Promise<BatchResult> {
  return apiRequest<BatchResult>(
    'POST', `${libraryPath(libraryId)}/items/batch`, payload)
}

/** 单张删除 = 进最近删除；用批量端点实现（见文件头取舍说明）。 */
export async function trashGalleryItem(
  docId: string,
  libraryId = GALLERY_LIBRARY,
): Promise<BatchResult> {
  const result = await batchGalleryItems({ action: 'delete', doc_ids: [docId] }, libraryId)
  if (result.succeeded < 1) {
    const failure = result.failed?.[0]
    throw new ApiError(
      'http', 400, `删除失败：${failure?.error || '未知原因'}`, failure?.error || '', '')
  }
  return result
}

export function listGalleryAlbums(libraryId = GALLERY_LIBRARY): Promise<{
  albums: GalleryAlbum[]
  count: number
}> {
  return apiRequest('GET', `${libraryPath(libraryId)}/albums`)
}

export function createGalleryAlbum(
  name: string,
  libraryId = GALLERY_LIBRARY,
): Promise<{ album: GalleryAlbum }> {
  return apiRequest('POST', `${libraryPath(libraryId)}/albums`, { name })
}

export function renameGalleryAlbum(
  albumId: string,
  name: string,
  libraryId = GALLERY_LIBRARY,
): Promise<{ album: GalleryAlbum }> {
  return apiRequest(
    'PATCH', `${libraryPath(libraryId)}/albums/${encodeURIComponent(albumId)}`, { name })
}

/** 删相册只把照片放回「未整理」，不删照片（返回 items_unfiled）。 */
export function deleteGalleryAlbum(
  albumId: string,
  libraryId = GALLERY_LIBRARY,
): Promise<{ deleted: boolean; album_id: string; items_unfiled: number }> {
  return apiRequest(
    'DELETE', `${libraryPath(libraryId)}/albums/${encodeURIComponent(albumId)}`)
}

export function listGalleryTags(libraryId = GALLERY_LIBRARY): Promise<{
  tags: GalleryTag[]
  count: number
}> {
  return apiRequest('GET', `${libraryPath(libraryId)}/tags`)
}

export function createGalleryTag(
  name: string,
  libraryId = GALLERY_LIBRARY,
): Promise<{ tag: GalleryTag }> {
  return apiRequest('POST', `${libraryPath(libraryId)}/tags`, { name })
}

export function renameGalleryTag(
  tagId: string,
  name: string,
  libraryId = GALLERY_LIBRARY,
): Promise<{ tag: GalleryTag }> {
  return apiRequest(
    'PATCH', `${libraryPath(libraryId)}/tags/${encodeURIComponent(tagId)}`, { name })
}

/** 删标签只解绑，不删照片（返回 items_untagged）。 */
export function deleteGalleryTag(
  tagId: string,
  libraryId = GALLERY_LIBRARY,
): Promise<{ deleted: boolean; tag_id: string; items_untagged: number }> {
  return apiRequest(
    'DELETE', `${libraryPath(libraryId)}/tags/${encodeURIComponent(tagId)}`)
}

/** 最近删除保留天数（`GET /knowledge/trash?limit=1` 的 `retention_days`；失败返回 null）。 */
export async function getGalleryRetentionDays(): Promise<number | null> {
  try {
    const body = await apiRequest<{ retention_days?: unknown }>(
      'GET', `knowledge/trash${query({ limit: 1 })}`)
    const days = Number(body?.retention_days)
    return Number.isFinite(days) && days > 0 ? Math.floor(days) : null
  } catch {
    return null
  }
}

/** 最近删除列表（服务端进入时惰性清理到期条目）。 */
export function listGalleryTrash(options?: {
  limit?: number
  cursor?: string | null
  libraryId?: string
}): Promise<TrashPage> {
  return apiRequest<TrashPage>(
    'GET',
    `${libraryPath(options?.libraryId ?? GALLERY_LIBRARY)}/trash${query({
      limit: options?.limit,
      cursor: options?.cursor,
    })}`,
  )
}

export function restoreGalleryItem(
  docId: string,
  libraryId = GALLERY_LIBRARY,
): Promise<{ restored: boolean; item?: GalleryItem }> {
  return apiRequest(
    'POST',
    `${libraryPath(libraryId)}/trash/${encodeURIComponent(docId)}/restore`,
  )
}

/** 清空最近删除：永久删除文档/切片/向量与回收目录原件并释放空间。 */
export function purgeGalleryTrash(libraryId = GALLERY_LIBRARY): Promise<{
  purged: number
  documents_removed: number
  libraries_removed?: number
  assets_purged: number
  files_removed: number
  bytes_freed: number
  cleanup_failed?: number
}> {
  return apiRequest(
    'DELETE', `${libraryPath(libraryId)}/trash${query({ confirm: 1 })}`)
}

export function getGalleryStorage(libraryId = GALLERY_LIBRARY): Promise<GalleryStorage> {
  return apiRequest<GalleryStorage>('GET', `${libraryPath(libraryId)}/storage`)
}
