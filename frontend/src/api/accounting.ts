/** 内置账本 API：金额整数分与元字符串并存，所有请求继承桌面认证/连接代次。 */
import {
  apiRequest,
  authHeaders,
  currentApiBase,
  describeApiErrorCode,
  joinUrl,
  noteUnauthorized,
} from './client'

export type AccountingType = 'EXPENSE' | 'INCOME'

export interface AccountingCategory {
  id: string
  name: string
  emoji: string
  type: AccountingType
  parent_id: string | null
  sort_order: number
  updated_at_ms: number
  is_deleted: boolean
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
  start: string
  end: string
  page: number
  page_size: number
  total: number
  has_more: boolean
  items: AccountingTransaction[]
}

export interface CategoryTotal {
  type: AccountingType
  category_id: string
  name: string
  emoji: string
  parent_name: string | null
  total_minor: number
  total: string
}

export interface DailyTotal {
  type: AccountingType
  date: string
  total_minor: number
  total: string
}

export interface AccountingStats {
  start: string
  end: string
  expense_total_minor: number
  expense_total: string
  income_total_minor: number
  income_total: string
  balance_minor: number
  balance: string
  totals: Array<{ type: AccountingType; total_minor: number; total: string }>
  category_totals: Record<AccountingType, CategoryTotal[]>
  daily_totals: Record<AccountingType, DailyTotal[]>
}

export interface TransactionInput {
  type: AccountingType
  amount: string
  category_id: string
  date: string
  note: string
}

export interface CategoryInput {
  name: string
  emoji: string
  type: AccountingType
  parent_id?: string | null
}

export interface CsvImportResult {
  imported: number
  skipped: number
  first_error: string | null
  errors: Array<{ row: number; reason: string }>
}

export function listCategories(type?: AccountingType): Promise<{ items: AccountingCategory[] }> {
  const query = type ? `?type=${encodeURIComponent(type)}` : ''
  return apiRequest('GET', `accounting/categories${query}`)
}

export function listTransactions(params: {
  start: string
  end: string
  type?: AccountingType | ''
  keyword?: string
  categoryIds?: string[]
  page?: number
  pageSize?: number
}): Promise<AccountingPage> {
  const query = new URLSearchParams({ start: params.start, end: params.end })
  if (params.type) query.set('type', params.type)
  if (params.keyword?.trim()) query.set('keyword', params.keyword.trim())
  if (params.categoryIds?.length) query.set('category_ids', params.categoryIds.join(','))
  query.set('page', String(params.page ?? 1))
  query.set('page_size', String(params.pageSize ?? 100))
  return apiRequest('GET', `accounting/transactions?${query.toString()}`)
}

export function getStats(params: {
  start: string
  end: string
  type?: AccountingType | ''
  keyword?: string
  categoryIds?: string[]
}): Promise<AccountingStats> {
  const query = new URLSearchParams({ start: params.start, end: params.end })
  if (params.type) query.set('type', params.type)
  if (params.keyword?.trim()) query.set('keyword', params.keyword.trim())
  if (params.categoryIds?.length) query.set('category_ids', params.categoryIds.join(','))
  return apiRequest('GET', `accounting/stats?${query.toString()}`)
}

export function createTransaction(input: TransactionInput): Promise<AccountingTransaction> {
  return apiRequest('POST', 'accounting/transactions', input)
}

export function updateTransaction(id: string, input: TransactionInput): Promise<AccountingTransaction> {
  return apiRequest('PUT', `accounting/transactions/${encodeURIComponent(id)}`, input)
}

export function deleteTransaction(id: string): Promise<{ deleted: boolean }> {
  return apiRequest('DELETE', `accounting/transactions/${encodeURIComponent(id)}`)
}

export function createCategory(input: CategoryInput): Promise<AccountingCategory> {
  return apiRequest('POST', 'accounting/categories', input)
}

export function updateCategory(id: string, input: Partial<CategoryInput>): Promise<AccountingCategory> {
  return apiRequest('PUT', `accounting/categories/${encodeURIComponent(id)}`, input)
}

export function deleteCategory(id: string): Promise<{ status: string }> {
  return apiRequest('DELETE', `accounting/categories/${encodeURIComponent(id)}`)
}

export async function importAccountingCsv(file: File): Promise<CsvImportResult> {
  const form = new FormData()
  form.append('file', file, file.name)
  const response = await fetch(joinUrl(currentApiBase(), 'accounting/import'), {
    method: 'POST', headers: authHeaders(), body: form,
  })
  noteUnauthorized(response)
  const body = await response.json().catch(() => ({})) as CsvImportResult & { error?: string }
  if (!response.ok) {
    throw new Error(describeApiErrorCode(body.error || '') || `导入失败（HTTP ${response.status}）`)
  }
  return body
}

/** 下载导入模板（GET /accounting/template）——桌面端默认给 Excel 可编辑的 xlsx。 */
export async function downloadAccountingTemplate(format: 'csv' | 'xlsx' = 'xlsx'): Promise<Blob> {
  const response = await fetch(
    joinUrl(currentApiBase(), `accounting/template?format=${encodeURIComponent(format)}`),
    { headers: authHeaders() },
  )
  noteUnauthorized(response)
  if (!response.ok) {
    const body = await response.json().catch(() => ({})) as { error?: string }
    throw new Error(describeApiErrorCode(body.error || '') || `模板下载失败（HTTP ${response.status}）`)
  }
  return response.blob()
}

/** 以认证 fetch 取 CSV Blob，避免把令牌放进下载 URL。 */
export async function downloadAccountingCsv(start: string, end: string): Promise<Blob> {
  const query = `start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`
  const response = await fetch(joinUrl(currentApiBase(), `accounting/export?${query}`), {
    headers: authHeaders(),
  })
  noteUnauthorized(response)
  if (!response.ok) {
    const body = await response.json().catch(() => ({})) as { error?: string }
    throw new Error(body.error || `导出失败（HTTP ${response.status}）`)
  }
  return response.blob()
}
