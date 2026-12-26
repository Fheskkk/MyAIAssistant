/** 账本共享状态：分类、本月汇总、写后失效与请求代次隔离。 */
import { computed, ref } from 'vue'
import {
  type AccountingCategory, type AccountingMeta, type AccountingStats,
  type AccountingTransaction, type TransactionInput,
  createTransaction, deleteTransaction, getAccountingMeta, getStats,
  listCategories, updateTransaction,
} from '../api/accounting'
import { currentMonth, monthRange } from '../accounting/format'
import { refreshHome, resetHomeState } from '../accounting/home'
import { settings } from './settings'

export const categories = ref<AccountingCategory[]>([])
export const meta = ref<AccountingMeta>({ earliest_date: null, latest_date: null })
export const monthSummary = ref<AccountingStats | null>(null)
export const stats = ref<AccountingStats | null>(null)
export const saving = ref(false)
export const loadingCategories = ref(false)
export const error = ref('')
export const notice = ref('')
/** 每次账目/分类写操作递增；明细、统计和小部件据此重读。 */
export const revision = ref(0)
let serial = 0

export const currentMonthRange = computed(() => monthRange(currentMonth()))

export async function loadCategories(requestId?: number, includeCounts = false): Promise<void> {
  loadingCategories.value = true
  try {
    const body = await listCategories(includeCounts)
    if (requestId === undefined || requestId === serial) categories.value = body.items
  } finally {
    if (requestId === undefined || requestId === serial) loadingCategories.value = false
  }
}

export async function loadMeta(requestId?: number): Promise<void> {
  const value = await getAccountingMeta()
  if (requestId === undefined || requestId === serial) meta.value = value
}

export async function loadMonthSummary(requestId?: number): Promise<void> {
  const range = currentMonthRange.value
  const value = await getStats(range.start, range.end)
  if (requestId === undefined || requestId === serial) monthSummary.value = value
}

export async function reloadAll(): Promise<void> {
  const requestId = ++serial
  error.value = ''
  try {
    const [cats, earliest] = await Promise.all([
      listCategories(false), getAccountingMeta(),
    ])
    if (requestId !== serial) return
    categories.value = cats.items
    meta.value = earliest
    await loadMonthSummary(requestId)
  } catch (e) {
    if (requestId === serial) error.value = e instanceof Error ? e.message : String(e)
  }
}

export function bumpRevision(): void {
  revision.value += 1
  void reloadAll()
}

export async function saveTransaction(
  input: TransactionInput, id?: string,
): Promise<AccountingTransaction | null> {
  saving.value = true
  error.value = ''
  try {
    const saved = id ? await updateTransaction(id, input) : await createTransaction(input)
    notice.value = id ? '账目已更新' : '账目已记下'
    bumpRevision()
    return saved
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
    return null
  } finally {
    saving.value = false
  }
}

export async function removeTransaction(id: string): Promise<boolean> {
  error.value = ''
  try {
    await deleteTransaction(id)
    notice.value = '账目已删除'
    bumpRevision()
    return true
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
    return false
  }
}

export function resetAccountingView(): void {
  serial += 1
  categories.value = []
  meta.value = { earliest_date: null, latest_date: null }
  monthSummary.value = null
  stats.value = null
  error.value = ''
  notice.value = ''
  saving.value = false
}

/** 连接切换时使所有进行中的账本请求失效。 */
export function invalidateAccountingRequests(): void {
  serial += 1
}

let refreshInFlight: Promise<void> | null = null

/**
 * 切回前台、切回账本页签或点击「重试」时统一刷新：
 * 重拉分类/日期范围/本月汇总与明细，并递增 revision 让统计页和日明细页重读。
 * 并发触发复用同一次刷新，不重复发请求；内部各自处理错误，不向调用方抛异常。
 */
export function refreshAccountingData(): Promise<void> {
  if (!settings.serverBase) return Promise.resolve()
  if (refreshInFlight) return refreshInFlight
  revision.value += 1
  const request = Promise.all([reloadAll(), refreshHome()])
    .then(() => undefined, () => undefined)
    .finally(() => {
      if (refreshInFlight === request) refreshInFlight = null
    })
  refreshInFlight = request
  return request
}

/**
 * 服务器地址或令牌变更后：作废在途旧请求、清空旧服务器的分类/汇总/明细与筛选，
 * 再按新连接重拉（旧响应由 serial 代次拦截，不会覆盖新服务器数据）。
 */
export function reloadAccountingForServerChange(): Promise<void> {
  invalidateAccountingRequests()
  resetAccountingView()
  resetHomeState()
  refreshInFlight = null
  revision.value += 1
  return refreshAccountingData()
}
