/**
 * api/knowledge ——知识资料列表（服务端键集游标分页）。
 *
 * 契约来源：`docs/design/knowledge-api.md` §2.1.1（`GET /knowledge/files`）：
 * - 每次最多返回 `limit` 条（缺省 50，服务端收口到 1..200），其余靠 `next_cursor`
 *   继续取，直到 `next_cursor` 为 `null`；
 * - `total` / `total_bytes` 是「过滤后全库」口径，与 `limit` / `cursor` 无关；
 *   只要占用数字时用 `limit=1` 取聚合值，不得对已加载页累加 `size`；
 * - `library_id` / `q` / `status` 由服务端过滤，客户端不本地筛选已加载页。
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

/** 一页知识资料；分页参数全部交给服务端，返回归一化后的页信封。 */
export async function listKnowledgeFiles(
  options?: KnowledgeFilesQuery,
): Promise<KnowledgeFilesPage> {
  const limit = options?.limit ?? KNOWLEDGE_PAGE_SIZE
  const raw = await apiRequest<Record<string, unknown>>(
    'GET',
    `knowledge/files${buildQuery({
      library_id: options?.library_id,
      q: options?.q,
      status: options?.status,
      limit,
      cursor: options?.cursor,
    })}`,
  )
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
