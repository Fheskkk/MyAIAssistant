/**
 * api/knowledge —— 知识库/图库/最近删除端点封装（资料唯一入口 `/knowledge/files*`）。
 *
 * 分工：
 * - 库实体与逐库索引：`/knowledge/libraries*`（列表、CRUD、删除进最近删除、恢复、索引状态/重建）。
 * - 资料：`/knowledge/files*`（上传、列表、详情、删除进最近删除；所有资料都是普通长期资料）。
 * - 图库条目：`/knowledge/libraries/{id}/items|images|albums|tags|trash|search|storage`。
 * - 统一最近删除：`/knowledge/trash`（查询/恢复/清空，覆盖资料、图库照片与自建库）。
 *
* 删除统一进「最近删除」：保留期由服务端 `knowledge.trash.retention_days` 决定，
 * 到期或清空才永久删除原件并释放空间。已移除（访问按未知路径返回 404 `not_found`，
 * 本模块不再封装）：旧 `/files*`、`/knowledge/libraries/{id}/files*`、
 * `POST /knowledge/libraries/{id}/restore`。
 *
 * 约定：错误体是扁平 `{error, detail}`，`apiRequest` 已抛 `ApiError`，界面上层只
 * 需要把 `message` 呈给用户；409 的 `current_revision` 等附加键从 `error.body` 读。
 */
import { apiRequest } from './client'

export type LibraryType = 'text' | 'image' | 'mixed'
export type LibraryStatus = 'active' | 'indexing' | 'error' | 'archived'

/**
 * 向量空间显示块：`space_id` 恒为库的有效空间（绑定空间或默认空间）；
 * `inherited=true` 表示 `embedding_space_id IS NULL`（跟随全局默认空间），
 * `override` 是显式绑定的空间 ID，`requires_rebuild` 表示有效空间里还有缺失向量。
 */
export interface LibraryEmbedding {
  space_id?: string | null
  provider?: string | null
  model?: string | null
  dimensions?: number | null
  status?: string
  inherited: boolean
  display: string
  override?: string | null
  requires_rebuild?: boolean
}

export interface LibraryIndexStatus {
  state: 'empty' | 'ready' | 'partial' | 'indexing' | 'error'
  documents: number
  failed_documents: number
  chunks: number
  vectors: number
  missing_vectors: number
  space_id?: string | null
  last_indexed_at?: string | null
  job?: LibraryIndexJob | null
}

export interface LibraryIndexJob {
  job_id: string
  library_id: string
  space_id?: string | null
  mode: 'missing' | 'full'
  state: 'queued' | 'running' | 'ready' | 'failed'
  processed: number
  total: number
  error?: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface KnowledgeLibrary {
  library_id: string
  name: string
  description?: string
  type: LibraryType
  type_label?: string
  builtin?: string | null
  source_kind?: string
  status: LibraryStatus
  ai_access: boolean
  revision?: number
  created_at?: string | null
  updated_at?: string | null
  embedding?: LibraryEmbedding
  index?: LibraryIndexStatus
}

export interface LibraryListBody {
  default_library_id: string
  libraries: KnowledgeLibrary[]
  count: number
}

/** 图库条目（`knowledge_documents` 行 + 侧表；原件只有 asset_id 引用）。 */
export interface GalleryItem {
  doc_id: string
  library_id: string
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
  /** 画面描述是否待生成（后端 2026-12-26 起返回；老客户端忽略即可）。 */
  caption_pending?: boolean
  /** 服务端返回 `{tag_id,name}` 对象数组；旧数据/测试替身可能是纯名字。 */
  tags?: GalleryTagRef[]
  url?: string | null
  /** 最近删除列表额外给出的到期时刻。 */
  expires_at?: string | null
  /** 最近删除条目为 true：缩略图改走回收目录预览端点。 */
  trash?: boolean
  /** 写入接口响应可选键：true 表示命中已有/已恢复条目（非新建）；列表接口不返回。 */
  duplicate?: boolean
}

/** 条目标签的两种形状（A9a 实际返回对象数组，客户端必须两种都认）。 */
export type GalleryTagRef = string | { tag_id?: string; name?: string }

export interface GalleryPage {
  items: GalleryItem[]
  next_cursor?: string | null
  count: number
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

/** 统一「最近删除」条目类型：资料文件 / 图库照片 / 整个自建知识库。 */
export type TrashItemType = 'document' | 'gallery' | 'library'

/** 统一最近删除条目（`GET /knowledge/trash` 的 items[]）。 */
export interface UnifiedTrashItem {
  trash_id: string
  item_type: TrashItemType
  doc_id: string | null
  library_id: string
  library_name: string
  filename: string
  size: number
  asset_id?: string | null
  trash_path?: string | null
  deleted_at: string | null
  expires_at: string | null
  retention_days: number
  days_remaining: number
  /** 库条目包含的资料数；文件/图库条目恒为 1。 */
  document_count?: number
}

export interface UnifiedTrashPage {
  items: UnifiedTrashItem[]
  next_cursor?: string | null
  count: number
  retention_days: number
  purged_expired: number
}

/** 清空最近删除的结果：永久删除并释放空间（bytes_freed 为回收目录释放的字节数）。 */
export interface TrashPurgeResult {
  purged: number
  documents_removed: number
  libraries_removed?: number
  assets_purged: number
  files_removed: number
  bytes_freed: number
  /** 回收副本删除失败数（记录已删、文件留作孤儿，由对账告警）。 */
  cleanup_failed?: number
}

/** 资料条目（`/knowledge/files` 的 `Document` 形状，服务端分页）。 */
export interface LibraryFile {
  doc_id: string
  filename: string
  library_id?: string | null
  content_type?: string | null
  ext?: string | null
  size?: number | null
  sha256?: string | null
  status: string
  error?: string | null
  chunk_count?: number | null
  created_at?: string | null
  /** 最近一次入库版本的时间（无版本行时回退 created_at；都没有 = null）。 */
  updated_at?: string | null
  version?: number | null
}

/**
 * 资料列表（`GET /knowledge/files`）的页码：`documents` 是当前页，
 * `count` 是当前页条数，`total` / `total_bytes` 是过滤后全量。
 * 不传 `library_id` 时服务端已排除日记与图库；客户端不得再本地筛选。
 */
export interface KnowledgeFilePage {
  documents: LibraryFile[]
  count?: number
  total?: number
  total_bytes?: number
  limit?: number
  next_cursor?: string | null
}

export interface BatchResult {
  action: string
  requested: number
  succeeded: number
  failed: { doc_id: string; error: string }[]
}

function query(params: Record<string, string | number | boolean | null | undefined>): string {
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

// ---------------------------------------------------------------- 库实体

export function listLibraries(options?: {
  includeIndex?: boolean
  includeArchived?: boolean
}): Promise<LibraryListBody> {
  return apiRequest<LibraryListBody>(
    'GET',
    `knowledge/libraries${query({
      include: options?.includeIndex ? 'index' : undefined,
      include_archived: options?.includeArchived ? 1 : undefined,
    })}`,
  )
}

export function getLibrary(libraryId: string): Promise<KnowledgeLibrary> {
  return apiRequest<KnowledgeLibrary>('GET', libraryPath(libraryId))
}

export function createLibrary(payload: {
  name: string
  description?: string
  type?: LibraryType
  embedding_space_id?: string | null
}): Promise<KnowledgeLibrary> {
  return apiRequest<KnowledgeLibrary>('POST', 'knowledge/libraries', payload)
}

export function updateLibrary(
  libraryId: string,
  payload: {
    name?: string
    description?: string
    type?: LibraryType
    ai_access?: boolean
    /** 逐库 embedding：传向量空间 ID 绑定；null = 回到跟随默认空间。 */
    embedding_space_id?: string | null
    expected_revision?: number
  },
): Promise<KnowledgeLibrary> {
  return apiRequest<KnowledgeLibrary>('PATCH', libraryPath(libraryId), payload)
}

/** `GET/PUT /knowledge/access` 的授权视图（与知识库 AI 访问授权卡同一形状）。 */
export interface LibraryAccessView {
  state: 'ready' | 'pending' | 'unavailable'
  revision: number
  libraries: { library_id: string; name: string; ai_access: boolean }[]
}

/**
 * 改单个库的 AI 访问授权：`PUT /knowledge/access/{library_id}`，成功返回整份视图。
 * 不带 `expected_revision`（新建后一次性置位，没有可冲突的旧版本）。
 * 错误：400 `invalid_content`；404 `unknown_library`；409 版本冲突；
 * 503 `library_access_unavailable`（授权面不可读写）。
 */
export function setLibraryAccess(
  libraryId: string,
  aiAccess: boolean,
): Promise<LibraryAccessView> {
  return apiRequest<LibraryAccessView>(
    'PUT',
    `knowledge/access/${encodeURIComponent(libraryId)}`,
    { ai_access: aiAccess },
  )
}

/** 删自建库结果：整库移入最近删除（可恢复，保留 N 天）。 */
export interface LibraryDeleteResult {
  deleted: boolean
  trash?: boolean
  mode: 'trash'
  restorable: boolean
  item_type?: 'library'
  library_id: string
  name?: string
  document_count?: number
  retention_days?: number
  expires_at?: string
}

/**
 * 把自建知识库整体移入最近删除（库名、说明、类型、AI 授权、资料与原件都保留，
 * 保留期内可用 `restoreLibraryFromTrash` 恢复；到期或清空才永久删除）。
 * `confirm` 必须在 query 且等于库 ID（缺省即用库 ID）。
 * 错误：400 `confirm_required`；403 `library_builtin_protected`；404
 * `library_not_found`；409 `index_job_running` / `library_directory_managed`；
 * 503 `catalog_unavailable`。
 */
export function deleteLibrary(
  libraryId: string,
  confirm: string = libraryId,
): Promise<LibraryDeleteResult> {
  return apiRequest<LibraryDeleteResult>(
    'DELETE', `${libraryPath(libraryId)}${query({ confirm })}`)
}

// ---------------------------------------------------------------- 向量空间

/** `GET /knowledge/embeddings/spaces` 的空间行（只取客户端用到的键）。 */
export interface EmbeddingSpaceInfo {
  space_id: string
  provider?: string | null
  model?: string | null
  dimensions?: number | null
  metric?: string | null
  status: string
  chunks?: number
  is_default?: boolean
  libraries?: string[]
  library_count?: number
  pause?: unknown
  job?: unknown
}

export interface EmbeddingSpacesBody {
  /** 默认空间（旧键 active_space_id 语义相同，仍保留兼容）。 */
  default_space_id?: string | null
  active_space_id?: string | null
  spaces: EmbeddingSpaceInfo[]
  remote_egress?: { enabled?: boolean; notice?: string }
}

/** 可用向量空间清单（知识库管理卡的逐库模型下拉用）。 */
export function listEmbeddingSpaces(): Promise<EmbeddingSpacesBody> {
  return apiRequest<EmbeddingSpacesBody>('GET', 'knowledge/embeddings/spaces')
}

export interface LibraryRestoreResult {
  restored: boolean
  item_type?: 'library'
  library_id: string
  name?: string
  ai_access?: boolean
  documents_restored?: number
  library?: KnowledgeLibrary | null
}

/**
 * 从最近删除整库恢复：`POST /knowledge/libraries/{id}/trash/restore`。
 * 与在用库重名返回 409 `library_name_conflict`（数据留在最近删除里不丢）。
 */
export function restoreLibraryFromTrash(libraryId: string): Promise<LibraryRestoreResult> {
  return apiRequest<LibraryRestoreResult>(
    'POST', `${libraryPath(libraryId)}/trash/restore`)
}

// ---------------------------------------------------------------- 逐库索引

export function getLibraryIndex(libraryId: string): Promise<LibraryIndexStatus> {
  return apiRequest<LibraryIndexStatus>('GET', `${libraryPath(libraryId)}/index`)
}

export function rebuildLibraryIndex(
  libraryId: string,
  mode: 'missing' | 'full' = 'missing',
): Promise<LibraryIndexJob> {
  return apiRequest<LibraryIndexJob>(
    'POST', `${libraryPath(libraryId)}/index/rebuild`, { mode })
}

export function getLibraryIndexJob(libraryId: string, jobId: string): Promise<LibraryIndexJob> {
  return apiRequest<LibraryIndexJob>(
    'GET',
    `${libraryPath(libraryId)}/index/jobs/${encodeURIComponent(jobId)}`,
  )
}

// ---------------------------------------------------------------- 主资料列表

/**
 * `GET /knowledge/files`：唯一资料列表入口。键集游标分页（`limit` 默认 50、上限
 * 200；`next_cursor` 为 null = 末页）。`library_id` / `q` / `status` 都在服务端
 * 过滤：不传 `library_id` 时默认排除日记与图库，客户端不再本地筛选。
 */
export function listKnowledgeFiles(options?: {
  library_id?: string | null
  q?: string
  status?: string
  limit?: number
  cursor?: string | null
}): Promise<KnowledgeFilePage> {
  return apiRequest<KnowledgeFilePage>(
    'GET',
    `knowledge/files${query({
      library_id: options?.library_id,
      q: options?.q,
      status: options?.status,
      limit: options?.limit,
      cursor: options?.cursor,
    })}`,
  )
}

/** 删资料结果：移入最近删除（可恢复，保留 N 天）。 */
export interface KnowledgeFileDeleteResult {
  deleted: boolean
  trash?: boolean
  doc_id?: string
  library_id?: string
  item_type?: TrashItemType | string
  retention_days?: number
  expires_at?: string
  status: string
}

/**
 * 删除资料：`DELETE /knowledge/files/{doc_id}`（无 confirm，移入最近删除）。
 * 200 `{deleted:true, trash:true, doc_id, retention_days, expires_at, status:"ok"}`；
 * 404 视为已删除；403 `library_readonly`（日记）不重试；409
 * `library_directory_managed`（目录同步资料不可删）；503 `pg_failed` 时资料仍在，
 * 可稍后重试。清空或到期才会永久删除原件并释放空间。
 */
export function deleteKnowledgeFile(docId: string): Promise<KnowledgeFileDeleteResult> {
  return apiRequest<KnowledgeFileDeleteResult>(
    'DELETE', `knowledge/files/${encodeURIComponent(docId)}`)
}

// ---------------------------------------------------------------- 图库条目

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

/**
 * 图片上传入图库：成功（201 新建 / 200 重传恢复已有条目，含 `duplicate`）返回 GalleryItem；
 * 当前已在图库返回 409 `item_exists`；音视频 415 `unsupported_media`。
 */
export function uploadGalleryImage(
  libraryId: string, file: File | Blob, filename?: string,
): Promise<GalleryItem> {
  const form = new FormData()
  form.append('file', file, filename ?? (file instanceof File ? file.name : 'image.jpg'))
  return apiRequest<GalleryItem>(
    'POST', `${libraryPath(libraryId)}/images`, form)
}

/** 引用已有资产入图库（对话图片「存入图库」，不复制字节）。 */
export function referenceGalleryAsset(
  libraryId: string,
  payload: {
    asset_id: string
    title?: string
    note?: string
    album_id?: string | null
    tags?: string[]
  },
): Promise<{ item?: GalleryItem; duplicate?: boolean; doc_id?: string }> {
  return apiRequest<{ item?: GalleryItem; duplicate?: boolean; doc_id?: string }>(
    'POST', `${libraryPath(libraryId)}/items`, payload)
}

export function getGalleryItem(libraryId: string, docId: string): Promise<GalleryItem> {
  return apiRequest<GalleryItem>(
    'GET', `${libraryPath(libraryId)}/items/${encodeURIComponent(docId)}`)
}

export function updateGalleryItem(
  libraryId: string,
  docId: string,
  payload: { title?: string; note?: string; album_id?: string | null; tags?: string[] },
): Promise<GalleryItem> {
  return apiRequest<GalleryItem>(
    'PATCH', `${libraryPath(libraryId)}/items/${encodeURIComponent(docId)}`, payload)
}

/** 手动补生成画面描述：成功 200 返回更新后的条目；未装配看图模型 503 vision_unavailable，转写失败 422 caption_empty。 */
export function generateGalleryItemCaption(
  libraryId: string,
  docId: string,
): Promise<GalleryItem> {
  return apiRequest<GalleryItem>(
    'POST', `${libraryPath(libraryId)}/items/${encodeURIComponent(docId)}/caption`)
}

/** 删除照片 = 进「最近删除」（30 天内可恢复）。 */
export function deleteGalleryItem(
  libraryId: string, docId: string,
): Promise<{ deleted: boolean; trash: boolean; retention_days: number; expires_at: string }> {
  return apiRequest<{
    deleted: boolean
    trash: boolean
    retention_days: number
    expires_at: string
  }>('DELETE', `${libraryPath(libraryId)}/items/${encodeURIComponent(docId)}`)
}

export type GalleryBatchAction = 'delete' | 'restore' | 'add_tags' | 'remove_tags' | 'set_album'

export function batchGalleryItems(
  libraryId: string,
  payload: {
    action: GalleryBatchAction
    doc_ids: string[]
    album_id?: string | null
    tags?: string[]
  },
): Promise<BatchResult> {
  return apiRequest<BatchResult>(
    'POST', `${libraryPath(libraryId)}/items/batch`, payload)
}

/** 图库搜索响应：保留 `query/items/count`，追加 `total` 与 `next_cursor`。 */
export interface GallerySearchPage extends GalleryPage {
  query: string
  total?: number
}

export interface GallerySearchOptions {
  limit?: number
  cursor?: string | null
  album_id?: string
  unfiled?: boolean
  tag?: string
}

/** 图库文本检索（按相关度排序、游标分页；`match` 标出命中字段）。 */
export function searchGallery(
  libraryId: string,
  q: string,
  options?: GallerySearchOptions,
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

export function galleryStorage(libraryId: string): Promise<GalleryStorage> {
  return apiRequest<GalleryStorage>('GET', `${libraryPath(libraryId)}/storage`)
}

// ---------------------------------------------------------------- 相册/标签

export function listAlbums(libraryId: string): Promise<{ albums: GalleryAlbum[]; count: number }> {
  return apiRequest<{ albums: GalleryAlbum[]; count: number }>(
    'GET', `${libraryPath(libraryId)}/albums`)
}

export function createAlbum(
  libraryId: string, name: string,
): Promise<{ album: GalleryAlbum }> {
  return apiRequest<{ album: GalleryAlbum }>(
    'POST', `${libraryPath(libraryId)}/albums`, { name })
}

export function renameAlbum(
  libraryId: string, albumId: string, name: string,
): Promise<{ album: GalleryAlbum }> {
  return apiRequest<{ album: GalleryAlbum }>(
    'PATCH',
    `${libraryPath(libraryId)}/albums/${encodeURIComponent(albumId)}`,
    { name },
  )
}

/** 删相册只把图放回「未整理」，不删图。 */
export function deleteAlbum(
  libraryId: string, albumId: string,
): Promise<{ deleted: boolean; items_unfiled: number }> {
  return apiRequest<{ deleted: boolean; items_unfiled: number }>(
    'DELETE', `${libraryPath(libraryId)}/albums/${encodeURIComponent(albumId)}`)
}

export function listTags(libraryId: string): Promise<{ tags: GalleryTag[]; count: number }> {
  return apiRequest<{ tags: GalleryTag[]; count: number }>(
    'GET', `${libraryPath(libraryId)}/tags`)
}

export function createTag(libraryId: string, name: string): Promise<{ tag: GalleryTag }> {
  return apiRequest<{ tag: GalleryTag }>(
    'POST', `${libraryPath(libraryId)}/tags`, { name })
}

export function renameTag(
  libraryId: string, tagId: string, name: string,
): Promise<{ tag: GalleryTag }> {
  return apiRequest<{ tag: GalleryTag }>(
    'PATCH', `${libraryPath(libraryId)}/tags/${encodeURIComponent(tagId)}`, { name })
}

/** 删标签只解绑，不删图。 */
export function deleteTag(
  libraryId: string, tagId: string,
): Promise<{ deleted: boolean; items_untagged: number }> {
  return apiRequest<{ deleted: boolean; items_untagged: number }>(
    'DELETE', `${libraryPath(libraryId)}/tags/${encodeURIComponent(tagId)}`)
}

// ---------------------------------------------------------------- 最近删除

export function listTrash(
  libraryId: string, options?: { limit?: number; cursor?: string | null },
): Promise<TrashPage> {
  return apiRequest<TrashPage>(
    'GET',
    `${libraryPath(libraryId)}/trash${query({
      limit: options?.limit,
      cursor: options?.cursor,
    })}`,
  )
}

export function restoreTrashItem(
  libraryId: string, docId: string,
): Promise<{ restored: boolean; item: GalleryItem }> {
  return apiRequest<{ restored: boolean; item: GalleryItem }>(
    'POST', `${libraryPath(libraryId)}/trash/${encodeURIComponent(docId)}/restore`)
}

/** 清空图库最近删除（永久删除文档/切片/向量与回收目录原件，释放空间）。 */
export function purgeTrash(libraryId: string): Promise<TrashPurgeResult> {
  return apiRequest<TrashPurgeResult>(
    'DELETE', `${libraryPath(libraryId)}/trash${query({ confirm: 1 })}`)
}

// ---------------------------------------------------------------- 统一最近删除（所有用户库）

/** `GET /knowledge/trash`：跨库最近删除（资料 / 图库照片 / 自建库；可分页、可按库筛选）。 */
export function listKnowledgeTrash(options?: {
  library_id?: string | null
  limit?: number
  cursor?: string | null
}): Promise<UnifiedTrashPage> {
  return apiRequest<UnifiedTrashPage>(
    'GET',
    `knowledge/trash${query({
      library_id: options?.library_id,
      limit: options?.limit,
      cursor: options?.cursor,
    })}`,
  )
}

/** `POST /knowledge/trash/{doc_id}/restore`：恢复最近删除里的资料或图库条目。 */
export function restoreKnowledgeTrashItem(docId: string): Promise<{
  restored: boolean
  item_type?: TrashItemType | string
  doc_id: string
  library_id: string
  title?: string
}> {
  return apiRequest(
    'POST', `knowledge/trash/${encodeURIComponent(docId)}/restore`)
}

/** `DELETE /knowledge/trash?confirm=1[&library_id=]`：永久删除并释放空间（可只清空某库）。 */
export function purgeKnowledgeTrash(options?: {
  library_id?: string | null
}): Promise<TrashPurgeResult> {
  return apiRequest<TrashPurgeResult>(
    'DELETE',
    `knowledge/trash${query({ confirm: 1, library_id: options?.library_id })}`,
  )
}
