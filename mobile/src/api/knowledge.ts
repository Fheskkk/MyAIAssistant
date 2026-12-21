/**
 * api/knowledge ——知识资料列表与删除（唯一资料入口 `/knowledge/files*`）。
 *
 * 契约来源：`.agent/docs/notes/design/knowledge-api.md` §2 / §4（A2 唯一资料入口 + 硬删除）：
 * - 唯一入口是 `/knowledge/files`；旧 `/files*`、
 *   `/knowledge/libraries/{id}/files*`、`/knowledge/libraries/{id}/restore` 一律
 *   410 `endpoint_gone`，客户端不再调用；
 * - 列表默认由服务端排除 `diary` / `gallery`，显式 `library_id` 才按库查；
 *   `q` / `status` / `limit` / `cursor` 都交给服务端，客户端不本地筛选；
 * - `total` / `total_bytes` 是「过滤后全库」口径，与 `limit` / `cursor` 无关；
 *   只要占用数字时用 `limit=1` 取聚合值，不得对已加载页累加 `size`；
 * - 删资料 `DELETE /knowledge/files/{doc_id}`（无 confirm）→ 200 `{deleted,status}`；
 *   404 视为已删除、403 `library_readonly` 不重试、503 `pg_failed` 可重试。
 *
 * 旧服务端（无 `total` / `total_bytes` / `next_cursor`）按「全量列表」降级：
 * `total` 退回本页条数（旧服务端本就一次返回全库）、总额与翻页标记为 `null`
 * （界面显示「状态不可用」，不用 0 冒充）。
 */
import { apiRequest } from './client'

/** 与服务端缺省一致的页大小；界面每次翻页用它。 */
export const KNOWLEDGE_PAGE_SIZE = 50

export interface KnowledgeDocumentRow {
  doc_id: string
  filename?: string | null
  library_id?: string | null
  ext?: string | null
  content_type?: string | null
  size?: number | null
  status?: string
  updated_at?: string | null
}

export interface KnowledgeFilesQuery {
  library_id?: string
  q?: string
  status?: string
  limit?: number
  cursor?: string | null
}

export interface KnowledgeFilesPage {
  documents: KnowledgeDocumentRow[]
  /** 当前页条数（服务端旧键名，= documents.length）。 */
  count: number
  /** 过滤后全库条数（搜索态即命中总数），与 limit/cursor 无关。 */
  total: number
  /** 过滤后全库原件字节合计；旧服务端缺席时为 null（不当 0）。 */
  total_bytes: number | null
  /** 服务端实际生效的页大小。 */
  limit: number
  /** 下一页游标；null = 末页。不透明，原样回传。 */
  next_cursor: string | null
}

/**
 * 资料面失败分类（服务端稳定错误码 → 客户端分支）：
 * - `endpoint_gone`：410，旧资料入口已下线（`/files*`、
 *   `/knowledge/libraries/{id}/files*`、库恢复）→ 提示升级，不重试；
 * - `library_readonly`：403，日记等只读库 → 不重试，不提供删除入口；
 * - `not_found`：404，条目已不存在 → 按「已删除」处理并从列表移除；
 * - `pg_failed`：503，服务端数据库暂时不可用 → 保留条目，可重试。
 */
export type KnowledgeFailure =
  | 'endpoint_gone'
  | 'library_readonly'
  | 'not_found'
  | 'pg_failed'
  | 'unknown'

export const KNOWLEDGE_FAILURE_TEXT: Record<KnowledgeFailure, string> = {
  endpoint_gone: '服务端已下线旧资料接口（410），请把服务端与安卓端升级到同一版本后再试。',
  library_readonly: '这个知识库是只读的（如日记），不能删除其中的资料。',
  not_found: '资料已不存在，已从列表移除。',
  pg_failed: '服务端数据库暂时不可用（503），资料已保留，可稍后重试。',
  unknown: '服务端返回了未预期的错误，请稍后重试。',
}

/** 知识资料接口错误：带分类，界面按 `kind` 分支而不是解析中文文案。 */
export class KnowledgeApiError extends Error {
  readonly kind: KnowledgeFailure
  readonly status: number
  readonly code: string

  constructor(kind: KnowledgeFailure, status: number, code: string, message: string) {
    super(message)
    this.name = 'KnowledgeApiError'
    this.kind = kind
    this.status = status
    this.code = code
  }
}

function errorField(error: unknown, key: 'status' | 'code'): string | number | undefined {
  if (!error || typeof error !== 'object') return undefined
  const value = (error as Record<string, unknown>)[key]
  if (key === 'status') return typeof value === 'number' ? value : undefined
  return typeof value === 'string' ? value : undefined
}

/** 任意请求错误 → 资料面分类（也认 `ApiError` 的 status/code 字段）。 */
export function knowledgeFailure(error: unknown): KnowledgeFailure {
  if (error instanceof KnowledgeApiError) return error.kind
  const status = errorField(error, 'status')
  const code = errorField(error, 'code')
  if (status === 410 || code === 'endpoint_gone') return 'endpoint_gone'
  if (status === 403 || code === 'library_readonly') return 'library_readonly'
  if (status === 404 || code === 'not_found' || code === 'library_not_found' || code === 'gone') {
    return 'not_found'
  }
  // 503 里的配置类错误（令牌/模型）不是数据库故障，保留原始提示，不归 pg_failed
  if (code === 'token_not_configured' || code === 'model_not_configured') return 'unknown'
  if (status === 503 || code === 'pg_failed') return 'pg_failed'
  return 'unknown'
}

/** 分类对应的默认中文说明（界面可在此基础上按场景补充）。 */
export function knowledgeFailureText(error: unknown): string {
  return KNOWLEDGE_FAILURE_TEXT[knowledgeFailure(error)]
}

/** 统一包装：分类已知的交给调用方分支；未知错误保留原始提示，不吞掉网络原因。 */
function asKnowledgeError(error: unknown): KnowledgeApiError {
  if (error instanceof KnowledgeApiError) return error
  const kind = knowledgeFailure(error)
  const status = errorField(error, 'status')
  const code = errorField(error, 'code')
  const raw = error instanceof Error ? error.message : ''
  const message = kind === 'unknown' && raw ? raw : KNOWLEDGE_FAILURE_TEXT[kind]
  return new KnowledgeApiError(
    kind,
    typeof status === 'number' ? status : 0,
    typeof code === 'string' ? code : '',
    message,
  )
}

function buildQuery(params: Record<string, string | number | null | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    search.set(key, String(value))
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

function numeric(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function normalizeDocument(value: unknown): KnowledgeDocumentRow | null {
  if (!value || typeof value !== 'object') return null
  const row = value as Record<string, unknown>
  const docId = typeof row.doc_id === 'string' ? row.doc_id : ''
  if (!docId) return null
  return row as unknown as KnowledgeDocumentRow
}

/** 一页知识资料；分页/筛选参数全部交给服务端，返回归一化后的页信封。 */
export async function listKnowledgeFiles(
  options?: KnowledgeFilesQuery,
): Promise<KnowledgeFilesPage> {
  const limit = options?.limit ?? KNOWLEDGE_PAGE_SIZE
  let raw: Record<string, unknown>
  try {
    raw = await apiRequest<Record<string, unknown>>(
      'GET',
      `knowledge/files${buildQuery({
        library_id: options?.library_id,
        q: options?.q,
        status: options?.status,
        limit,
        cursor: options?.cursor,
      })}`,
    )
  } catch (error) {
    // 410 旧入口 / 403 只读库：分类上抛，界面据此换文案且不重试。
    throw asKnowledgeError(error)
  }
  const documents = Array.isArray(raw?.documents)
    ? raw.documents
      .map(normalizeDocument)
      .filter((doc): doc is KnowledgeDocumentRow => doc !== null)
    : []
  const count = numeric(raw?.count) ?? documents.length
  const nextCursor = typeof raw?.next_cursor === 'string' && raw.next_cursor
    ? raw.next_cursor
    : null
  return {
    documents,
    count,
    total: numeric(raw?.total) ?? count,
    total_bytes: numeric(raw?.total_bytes),
    limit: numeric(raw?.limit) ?? limit,
    next_cursor: nextCursor,
  }
}

/** 知识库清单条目（「我的 → 知识库」只读展示）。 */
export interface KnowledgeLibraryRow {
  library_id: string
  name: string
  /** 服务端说明；缺失/空串都按「未填写」展示（不编造）。 */
  description: string | null
  /** AI 是否可读；字段缺失时为 null（界面显示「状态未知」）。 */
  ai_access: boolean | null
  /** `?include=index` 的资料数；旧服务端没有 index 时为 null。 */
  documents: number | null
  /** 库更新时间；旧服务端没有该键时为 null。 */
  updated_at: string | null
}

export interface KnowledgeLibraryCatalog {
  libraries: KnowledgeLibraryRow[]
}

function textField(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

function booleanField(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null
}

function normalizeLibrary(value: unknown): KnowledgeLibraryRow | null {
  if (!value || typeof value !== 'object') return null
  const row = value as Record<string, unknown>
  const libraryId = textField(row.library_id)
  if (!libraryId) return null
  const index = row.index && typeof row.index === 'object'
    ? row.index as Record<string, unknown>
    : null
  return {
    library_id: libraryId,
    name: textField(row.name) ?? libraryId,
    description: textField(row.description),
    ai_access: booleanField(row.ai_access),
    documents: numeric(row.documents) ?? numeric(index?.documents),
    updated_at: textField(row.updated_at),
  }
}

/**
 * 知识库清单（只读）：`GET /knowledge/libraries?include=index`。
 *
 * 字段缺失按「未知」降级，不猜默认值：旧服务端没有 `description` /
 * `updated_at` / `index` 时显示「说明未填写」并隐藏资料数与更新时间；
 * `ai_access` 缺失显示「状态未知」。移动端不建库、不删库、不选库。
 */
export async function listKnowledgeLibraries(): Promise<KnowledgeLibraryCatalog> {
  let raw: Record<string, unknown>
  try {
    raw = await apiRequest<Record<string, unknown>>(
      'GET', 'knowledge/libraries?include=index')
  } catch (error) {
    throw asKnowledgeError(error)
  }
  const libraries = Array.isArray(raw?.libraries)
    ? raw.libraries
      .map(normalizeLibrary)
      .filter((row): row is KnowledgeLibraryRow => row !== null)
    : []
  return { libraries }
}

export interface KnowledgeDeleteResult {
  deleted: boolean
  /** 服务端状态标记（当前恒为 `ok`）；缺失按 `ok` 处理。 */
  status: string
}

/**
 * 删资料：`DELETE /knowledge/files/{doc_id}`（硬删除，无 confirm）。
 * 200 → `{deleted, status}`；404 / 403 / 503 由 `knowledgeFailure` 分类，
 * 调用方自行决定「已删除 / 不重试 / 保留重试」。
 */
export async function deleteKnowledgeFile(docId: string): Promise<KnowledgeDeleteResult> {
  const id = typeof docId === 'string' ? docId.trim() : ''
  if (!id) {
    throw new KnowledgeApiError('unknown', 0, '', '缺少 doc_id，无法删除资料')
  }
  let raw: Record<string, unknown>
  try {
    raw = await apiRequest<Record<string, unknown>>(
      'DELETE',
      `knowledge/files/${encodeURIComponent(id)}`,
    )
  } catch (error) {
    throw asKnowledgeError(error)
  }
  return {
    deleted: raw?.deleted !== false,
    status: typeof raw?.status === 'string' && raw.status ? raw.status : 'ok',
  }
}
