/**
 * 明细页历史分块状态：每次加载 6 个月，按年/月/日组装。
 * 与简记一致，筛选作用于全部历史；旧请求由 serial 隔离。
 */
import { computed, ref } from 'vue'
import {
  type AccountingTransaction, type AccountingType, listTransactions,
} from '../api/accounting'
import { getAccountingMeta } from '../api/accounting'
import { currentMonth, monthRange, shiftMonth } from './format'

export interface HomeFilter {
  type: AccountingType | ''
  keyword: string
  /** null = 不限分类；空数组 = 明确不选任何分类（结果为空）。 */
  categoryIds: string[] | null
}

export interface LoadedMonth {
  month: string
  transactions: AccountingTransaction[]
}

export interface HomeRow {
  id: string
  categoryId: string
  categoryName: string
  note: string
  amountMinor: number
  isExpense: boolean
  date: string
}

export interface DaySection {
  date: string
  expenseMinor: bigint
  incomeMinor: bigint
  rows: HomeRow[]
}

export type HomeItem =
  | { kind: 'year'; year: number; expanded: boolean }
  | {
    kind: 'month'; month: string; expanded: boolean
    expenseMinor: bigint; incomeMinor: bigint
  }
  | { kind: 'day'; section: DaySection }

const CHUNK_MONTHS = 6
const MAX_CHUNKS = 60

export const homeFilter = ref<HomeFilter>({ type: '', keyword: '', categoryIds: null })
export const loadedMonths = ref<LoadedMonth[]>([])
export const homeLoading = ref(false)
export const homeLoadingMore = ref(false)
export const homeEndReached = ref(false)
export const homeError = ref('')

let startMonth = currentMonth()
let earliestMonth: string | null = null
let fetchedMonths = new Set<string>()
let serial = 0
let ready = false
const yearOverrides = new Map<number, boolean>()
const monthOverrides = new Map<string, boolean>()
const viewportHeight = ref(600)

function compareMonth(a: string, b: string): number {
  return a.localeCompare(b)
}

function maxMonth(...values: Array<string | null>): string {
  return values.filter(Boolean).sort((a, b) => compareMonth(b!, a!))[0] || currentMonth()
}

function previousMonth(month: string): string {
  return shiftMonth(month, -1)
}

function monthKeys(from: string, to: string): string[] {
  const result: string[] = []
  let cursor = to
  while (compareMonth(cursor, from) >= 0) {
    result.push(cursor)
    if (cursor === from) break
    cursor = previousMonth(cursor)
  }
  return result
}

function groupByMonth(rows: AccountingTransaction[]): LoadedMonth[] {
  const groups = new Map<string, AccountingTransaction[]>()
  for (const row of rows) {
    const month = row.date.slice(0, 7)
    const list = groups.get(month) ?? []
    list.push(row)
    groups.set(month, list)
  }
  return [...groups.entries()]
    .map(([month, transactions]) => ({ month, transactions }))
    .sort((a, b) => compareMonth(b.month, a.month))
}

async function fetchChunk(chunkEnd: string, requestId: number): Promise<AccountingTransaction[]> {
  const chunkStart = shiftMonth(chunkEnd, -(CHUNK_MONTHS - 1))
  const first = monthRange(chunkStart).start
  const last = monthRange(chunkEnd).end
  const filter = homeFilter.value
  const rows: AccountingTransaction[] = []
  let page = 1
  while (true) {
    const result = await listTransactions(first, last, filter.type, page, {
      keyword: filter.keyword,
      categoryIds: filter.categoryIds,
    })
    if (requestId !== serial) return []
    rows.push(...result.items)
    if (!result.has_more) break
    page += 1
  }
  return rows
}

async function loadNextChunk(requestId: number): Promise<boolean> {
  if (homeEndReached.value) return false
  if (homeFilter.value.categoryIds?.length === 0) {
    homeEndReached.value = true
    return false
  }
  if (!earliestMonth) {
    homeEndReached.value = true
    return false
  }
  const chunkEnd = fetchedMonths.size
    ? previousMonth([...fetchedMonths].sort((a, b) => compareMonth(a, b))[0])
    : startMonth
  const floor = earliestMonth
  if (compareMonth(chunkEnd, floor) < 0) {
    homeEndReached.value = true
    return false
  }
  const chunkStart = maxMonth(floor, shiftMonth(chunkEnd, -(CHUNK_MONTHS - 1)))
  const rows = await fetchChunk(chunkEnd, requestId)
  if (requestId !== serial) return false
  for (const month of monthKeys(chunkStart, chunkEnd)) fetchedMonths.add(month)
  if (rows.length) {
    const merged = new Map(loadedMonths.value.map((item) => [item.month, item.transactions]))
    for (const group of groupByMonth(rows)) merged.set(group.month, group.transactions)
    loadedMonths.value = [...merged.entries()]
      .map(([month, transactions]) => ({ month, transactions }))
      .sort((a, b) => compareMonth(b.month, a.month))
  }
  if (compareMonth(chunkStart, floor) <= 0) homeEndReached.value = true
  return rows.length > 0
}

async function loadLoop(requestId: number): Promise<void> {
  let guard = 0
  while (!homeEndReached.value && guard++ < MAX_CHUNKS && requestId === serial) {
    if (await loadNextChunk(requestId)) break
  }
}

export async function resetHome(): Promise<void> {
  const requestId = ++serial
  homeLoading.value = true
  homeError.value = ''
  loadedMonths.value = []
  fetchedMonths = new Set()
  homeEndReached.value = false
  ready = false
  try {
    const info = await getAccountingMeta()
    if (requestId !== serial) return
    earliestMonth = info.earliest_date?.slice(0, 7) ?? null
    startMonth = maxMonth(currentMonth(), info.latest_date?.slice(0, 7) ?? null)
    ready = true
    if (!earliestMonth || homeFilter.value.categoryIds?.length === 0) {
      homeEndReached.value = true
      return
    }
    await loadLoop(requestId)
  } catch (e) {
    if (requestId === serial) homeError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (requestId === serial) homeLoading.value = false
  }
}

export async function loadMoreHome(): Promise<void> {
  if (homeLoading.value || homeLoadingMore.value || homeEndReached.value || !ready) return
  const requestId = serial
  homeLoadingMore.value = true
  try {
    await loadLoop(requestId)
  } catch (e) {
    if (requestId === serial) homeError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (requestId === serial) homeLoadingMore.value = false
  }
}

/** 写后重读已加载月份，保留用户展开状态和滚动位置。 */
export async function refreshHome(): Promise<void> {
  if (!ready || !fetchedMonths.size) {
    if (ready && homeEndReached.value) return
    await resetHome()
    return
  }
  const requestId = serial
  homeError.value = ''
  try {
    const oldest = [...fetchedMonths].sort((a, b) => compareMonth(a, b))[0]
    const newest = [...fetchedMonths].sort((a, b) => compareMonth(b, a))[0]
    const first = monthRange(oldest).start
    const last = monthRange(newest).end
    const filter = homeFilter.value
    const rows: AccountingTransaction[] = []
    let page = 1
    while (true) {
      const result = await listTransactions(first, last, filter.type, page, {
        keyword: filter.keyword, categoryIds: filter.categoryIds,
      })
      if (requestId !== serial) return
      rows.push(...result.items)
      if (!result.has_more) break
      page += 1
    }
    loadedMonths.value = groupByMonth(rows)
    const info = await getAccountingMeta()
    if (requestId !== serial) return
    earliestMonth = info.earliest_date?.slice(0, 7) ?? null
    homeEndReached.value = !earliestMonth || compareMonth(oldest, earliestMonth) <= 0
  } catch (e) {
    if (requestId === serial) homeError.value = e instanceof Error ? e.message : String(e)
  }
}

export async function applyHomeFilter(next: HomeFilter): Promise<void> {
  homeFilter.value = {
    ...next,
    categoryIds: next.categoryIds ? [...next.categoryIds] : null,
  }
  await resetHome()
}

export function toggleYear(year: number): void {
  const automatic = year === new Date().getFullYear() ||
    loadedMonths.value.some((month) => month.month.startsWith(`${year}-`)
      && autoExpanded.value.has(month.month))
  const expanded = yearOverrides.get(year) ?? automatic
  yearOverrides.set(year, !expanded)
}

export function toggleMonth(month: string): void {
  const expanded = monthOverrides.get(month) ?? false
  monthOverrides.set(month, !expanded)
}

export function setHomeViewport(height: number): void {
  if (height > 0) viewportHeight.value = height
}

/** 新建保存后定位：确保目标月份加载并展开。 */
export async function ensureHomeVisible(date: string): Promise<void> {
  const target = date.slice(0, 7)
  monthOverrides.set(target, true)
  yearOverrides.set(Number(target.slice(0, 4)), true)
  if (!fetchedMonths.has(target)) {
    const requestId = ++serial
    homeLoading.value = true
    loadedMonths.value = []
    fetchedMonths = new Set()
    homeEndReached.value = false
    startMonth = maxMonth(currentMonth(), target)
    try {
      const info = await getAccountingMeta()
      if (requestId !== serial) return
      earliestMonth = info.earliest_date?.slice(0, 7) ?? null
      ready = true
      let guard = 0
      while (!fetchedMonths.has(target) && !homeEndReached.value
             && guard++ < MAX_CHUNKS && requestId === serial) {
        await loadNextChunk(requestId)
      }
    } finally {
      if (requestId === serial) homeLoading.value = false
    }
  }
}

function sumsFor(month: LoadedMonth): { expense: bigint; income: bigint } {
  let expense = 0n
  let income = 0n
  for (const txn of month.transactions) {
    if (txn.type === 'EXPENSE') expense += BigInt(txn.amount_minor)
    else income += BigInt(txn.amount_minor)
  }
  return { expense, income }
}

function daySections(month: LoadedMonth): DaySection[] {
  const byDate = new Map<string, AccountingTransaction[]>()
  for (const txn of month.transactions) {
    const list = byDate.get(txn.date) ?? []
    list.push(txn)
    byDate.set(txn.date, list)
  }
  return [...byDate.entries()]
    .sort(([a], [b]) => b.localeCompare(a))
    .map(([date, rows]) => {
      let expense = 0n
      let income = 0n
      return {
        date,
        expenseMinor: rows.reduce((sum, txn) => {
          if (txn.type === 'EXPENSE') {
            expense += BigInt(txn.amount_minor)
            return sum + BigInt(txn.amount_minor)
          }
          income += BigInt(txn.amount_minor)
          return sum
        }, 0n),
        incomeMinor: income,
        rows: rows.map((txn) => ({
          id: txn.id,
          categoryId: txn.category_id,
          categoryName: txn.category_name || '其它',
          note: txn.note,
          amountMinor: txn.amount_minor,
          isExpense: txn.type === 'EXPENSE',
          date: txn.date,
        })),
      }
    })
}

const autoExpanded = computed(() => {
  const result = new Set<string>()
  let used = 0
  let lastYear: number | null = null
  for (const month of loadedMonths.value) {
    if (used >= viewportHeight.value) break
    const year = Number(month.month.slice(0, 4))
    if (year !== lastYear) {
      used += 40
      lastYear = year
    }
    result.add(month.month)
    used += 27
    const days = new Set(month.transactions.map((txn) => txn.date))
    used += days.size * 28 + month.transactions.length * 58
  }
  return result
})

export const homeItems = computed<HomeItem[]>(() => {
  const items: HomeItem[] = []
  const years = new Map<number, LoadedMonth[]>()
  for (const month of loadedMonths.value) {
    const year = Number(month.month.slice(0, 4))
    const list = years.get(year) ?? []
    list.push(month)
    years.set(year, list)
  }
  const currentYear = new Date().getFullYear()
  for (const [year, months] of years) {
    const expanded = yearOverrides.get(year) ?? (year === currentYear ||
      months.some((month) => autoExpanded.value.has(month.month)))
    items.push({ kind: 'year', year, expanded })
    if (!expanded) continue
    for (const month of months) {
      const totals = sumsFor(month)
      const monthExpanded = monthOverrides.get(month.month) ??
        autoExpanded.value.has(month.month)
      items.push({
        kind: 'month', month: month.month, expanded: monthExpanded,
        expenseMinor: totals.expense, incomeMinor: totals.income,
      })
      if (monthExpanded) {
        for (const section of daySections(month)) items.push({ kind: 'day', section })
      }
    }
  }
  return items
})

export function resetHomeState(): void {
  serial += 1
  ready = false
  loadedMonths.value = []
  homeFilter.value = { type: '', keyword: '', categoryIds: null }
  homeEndReached.value = false
  homeLoading.value = false
  homeLoadingMore.value = false
  homeError.value = ''
  fetchedMonths = new Set()
  yearOverrides.clear()
  monthOverrides.clear()
  ready = false
}
