/** 移动端账本 API：复用后端 /accounting 契约与统一 Bearer 鉴权。 */
import { apiRequest, joinUrl } from './client'
import { settings } from '../stores/settings'

export type AccountingType = 'EXPENSE' | 'INCOME'

export interface AccountingCategory {
  id: string
  name: string
  emoji: string
  type: AccountingType
  parent_id: string | null
  sort_order: number
  is_deleted: boolean
  is_protected?: boolean
  record_count?: number
}

export interface AccountingTransaction {
  id: string
  type: AccountingType
  amount_minor: number
  amount: string
  category_id: string
  category_name: string | null
  parent_category_name: string | null
  date: string
  note: string
  created_at_ms: number
  updated_at_ms: number
}

export interface AccountingPage {
  total: number
  has_more: boolean
  items: AccountingTransaction[]
}

export interface CategoryTotal {
  category_id: string
  name: string
  emoji: string
  parent_name: string | null
  total_minor: number
}

export interface DailyTotal {
  date: string
  total_minor: number
}

export interface DailyCategoryTotal {
  date: string
  category_id: string
  name: string
  total_minor: number
}

export interface AccountingStats {
  expense_total_minor: number
  income_total_minor: number
  balance_minor: number
  category_totals: Record<AccountingType, CategoryTotal[]>
  daily_totals: Record<AccountingType, DailyTotal[]>
  daily_category_totals?: Record<AccountingType, DailyCategoryTotal[]>
}

export interface TransactionInput {
  type: AccountingType
  amount: string
  category_id: string
  date: string
  note: string
}

export interface AccountingFilter {
  keyword?: string
  categoryIds?: string[] | null
}

export interface AccountingMeta {
  earliest_date: string | null
  latest_date: string | null
}

export interface CsvImportResult {
  imported: number
  skipped: number
  first_error: string | null
  errors?: Array<{ row: number; reason: string }>
}

export interface DownloadedAccountingFile {
  data: ArrayBuffer
  filename: string
  contentType: string
}

export function listCategories(includeCounts = false): Promise<{ items: AccountingCategory[] }> {
  const query = includeCounts ? '?include_counts=true' : ''
  return apiRequest('GET', `accounting/categories${query}`)
}

export function listTransactions(
  start: string, end: string, type?: AccountingType | '', page = 1,
  filter: AccountingFilter = {}, pageSize = 200,
): Promise<AccountingPage> {
  const query = new URLSearchParams({
    start, end, page_size: String(pageSize), page: String(page),
  })
  if (type) query.set('type', type)
  if (filter.keyword?.trim()) query.set('keyword', filter.keyword.trim())
  if (filter.categoryIds?.length) query.set('category_ids', filter.categoryIds.join(','))
  return apiRequest('GET', `accounting/transactions?${query.toString()}`)
}

export function getStats(
  start: string, end: string, type?: AccountingType | '',
  filter: AccountingFilter = {},
): Promise<AccountingStats> {
  const query = new URLSearchParams({ start, end })
  if (type) query.set('type', type)
  if (filter.keyword?.trim()) query.set('keyword', filter.keyword.trim())
  if (filter.categoryIds?.length) query.set('category_ids', filter.categoryIds.join(','))
  return apiRequest('GET', `accounting/stats?${query.toString()}`)
}

export function getAccountingMeta(): Promise<AccountingMeta> {
  return apiRequest('GET', 'accounting/meta')
}

export function getTransaction(id: string): Promise<AccountingTransaction> {
  return apiRequest('GET', `accounting/transactions/${encodeURIComponent(id)}`)
}

export function createTransaction(input: TransactionInput): Promise<AccountingTransaction> {
  return apiRequest('POST', 'accounting/transactions', input)
}

export function updateTransaction(id: string, input: TransactionInput): Promise<AccountingTransaction> {
  return apiRequest('PUT', `accounting/transactions/${encodeURIComponent(id)}`, input)
}

export function deleteTransaction(id: string): Promise<unknown> {
  return apiRequest('DELETE', `accounting/transactions/${encodeURIComponent(id)}`)
}

export function createCategory(input: {
  name: string; emoji: string; type: AccountingType; parent_id?: string | null;
}): Promise<AccountingCategory> {
  return apiRequest('POST', 'accounting/categories', input)
}

export function updateCategory(
  id: string, input: { name: string; emoji: string },
): Promise<AccountingCategory> {
  return apiRequest('PUT', `accounting/categories/${encodeURIComponent(id)}`, input)
}

export function deleteCategory(id: string): Promise<unknown> {
  return apiRequest('DELETE', `accounting/categories/${encodeURIComponent(id)}`)
}

export function moveCategory(id: string, direction: -1 | 1): Promise<AccountingCategory> {
  return apiRequest(
    'POST', `accounting/categories/${encodeURIComponent(id)}/move`, { direction },
  )
}

function authHeaders(): Record<string, string> {
  const headers: Record<string, string> = {}
  if (settings.apiToken.trim()) headers.Authorization = `Bearer ${settings.apiToken.trim()}`
  return headers
}

export async function importAccountingFile(
  content: Blob | ArrayBuffer,
  filename: string,
): Promise<CsvImportResult> {
  const form = new FormData()
  const blob = content instanceof Blob ? content : new Blob([content])
  form.append('file', blob, filename)
  const response = await fetch(joinUrl(settings.serverBase, 'accounting/import'), {
    method: 'POST', headers: authHeaders(), body: form,
  })
  const body = await response.json().catch(() => ({})) as CsvImportResult & {
    error?: string
    detail?: string
  }
  // 错误体统一为 {error: 稳定码, detail: 中文}：提示取 detail，缺 detail 时用 error 兜底
  if (!response.ok) throw new Error(body.detail || body.error || `导入失败（HTTP ${response.status}）`)
  return body
}

async function download(path: string): Promise<DownloadedAccountingFile> {
  const response = await fetch(joinUrl(settings.serverBase, path), { headers: authHeaders() })
  if (!response.ok) {
    const body = await response.json().catch(() => ({})) as { error?: string; detail?: string }
    throw new Error(body.detail || body.error || `下载失败（HTTP ${response.status}）`)
  }
  const disposition = response.headers.get('content-disposition') || ''
  const match = /filename="?([^";]+)"?/i.exec(disposition)
  return {
    data: await response.arrayBuffer(),
    filename: match?.[1] || 'accounting.csv',
    contentType: response.headers.get('content-type') || 'application/octet-stream',
  }
}

export async function downloadTemplate(format: 'csv' | 'xlsx'): Promise<DownloadedAccountingFile> {
  return download(`accounting/template?format=${format}`)
}

export async function downloadExport(start: string, end: string): Promise<DownloadedAccountingFile> {
  const query = `start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`
  return download(`accounting/export?${query}`)
}
