<script setup lang="ts">
/** 内置账本：月度明细/统计、写后重读、分类管理与 CSV 迁移。 */
import { computed, onMounted, ref, watch } from 'vue'
import {
  type AccountingCategory, type AccountingStats, type AccountingTransaction,
  type AccountingType,
  deleteTransaction, downloadAccountingCsv, downloadAccountingTemplate, getStats,
  importAccountingCsv, listCategories, listTransactions,
} from '../api/accounting'
import {
  currentMonth, formatMinor, monthLabel, monthRange, shiftMonth, signedMinor,
} from '../accounting/format'
import { connectionEpoch } from '../stores/connectionEpoch'
import ErrorBanner from '../components/ErrorBanner.vue'
import MiniBarChart, { type BarItem } from '../components/MiniBarChart.vue'
import TransactionForm from '../components/accounting/TransactionForm.vue'
import CategoryManager from '../components/accounting/CategoryManager.vue'

const month = ref(currentMonth())
const view = ref<'transactions' | 'stats'>('transactions')
const typeFilter = ref<AccountingType | ''>('')
const keyword = ref('')
const searchInput = ref('')
const transactions = ref<AccountingTransaction[]>([])
const categories = ref<AccountingCategory[]>([])
const stats = ref<AccountingStats | null>(null)
const total = ref(0)
const page = ref(1)
const hasMore = ref(false)
const loadingMore = ref(false)
const loading = ref(false)
const errorText = ref('')
const notice = ref('')
const showForm = ref(false)
const showCategories = ref(false)
const editing = ref<AccountingTransaction | null>(null)
const importing = ref(false)
const exporting = ref(false)
const templateBusy = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
let requestSerial = 0

const range = computed(() => monthRange(month.value))
const visibleCategoryTotal = computed(() => {
  if (!stats.value) return []
  if (typeFilter.value) return stats.value.category_totals[typeFilter.value] ?? []
  return [...stats.value.category_totals.EXPENSE, ...stats.value.category_totals.INCOME]
    .sort((a, b) => b.total_minor - a.total_minor)
})
const dailyItems = computed<BarItem[]>(() => {
  if (!stats.value) return []
  const types = typeFilter.value ? [typeFilter.value] : ['EXPENSE', 'INCOME'] as AccountingType[]
  const byDate = new Map<string, number>()
  for (const type of types) {
    for (const item of stats.value.daily_totals[type] ?? []) {
      byDate.set(item.date, (byDate.get(item.date) ?? 0) + item.total_minor)
    }
  }
  return [...byDate.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([date, minor]) => ({
    label: date.slice(8), value: minor / 100,
  }))
})

function categoryName(txn: AccountingTransaction): string {
  return [txn.parent_category_name, txn.category_name].filter(Boolean).join(' / ') || '未分类'
}

async function loadCategories(): Promise<void> {
  const epoch = connectionEpoch.value
  const body = await listCategories()
  if (epoch === connectionEpoch.value) categories.value = body.items
}

async function reload(): Promise<void> {
  page.value = 1
  await loadPage(true)
}

async function loadPage(reset: boolean): Promise<void> {
  const serial = ++requestSerial
  const epoch = connectionEpoch.value
  if (reset) loading.value = true
  else loadingMore.value = true
  errorText.value = ''
  try {
    const requestedPage = reset ? 1 : page.value + 1
    const [result, summary] = await Promise.all([
      listTransactions({
        ...range.value, type: typeFilter.value, keyword: keyword.value,
        page: requestedPage, pageSize: 200,
      }),
      getStats({
        ...range.value, type: typeFilter.value, keyword: keyword.value,
      }),
    ])
    if (serial !== requestSerial || epoch !== connectionEpoch.value) return
    transactions.value = reset ? result.items : [...transactions.value, ...result.items]
    total.value = result.total
    page.value = result.page
    hasMore.value = result.has_more
    stats.value = summary
  } catch (e) {
    if (serial === requestSerial) errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (serial === requestSerial) {
      loading.value = false
      loadingMore.value = false
    }
  }
}

function loadMore(): void {
  if (!loadingMore.value && hasMore.value) void loadPage(false)
}

async function reloadAll(): Promise<void> {
  try {
    await loadCategories()
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  }
  await reload()
}

function changeMonth(delta: number): void {
  month.value = shiftMonth(month.value, delta)
  void reload()
}

function applySearch(): void {
  keyword.value = searchInput.value.trim()
  void reload()
}

function openCreate(): void {
  editing.value = null
  showForm.value = true
}

function openEdit(txn: AccountingTransaction): void {
  editing.value = txn
  showForm.value = true
}

async function onSaved(): Promise<void> {
  showForm.value = false
  editing.value = null
  notice.value = '账目已保存'
  await reload()
}

async function remove(txn: AccountingTransaction): Promise<void> {
  if (!window.confirm(`删除这笔 ${formatMinor(txn.amount_minor, true)} 的记录？`)) return
  errorText.value = ''
  try {
    await deleteTransaction(txn.id)
    notice.value = '账目已删除'
    await reload()
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  }
}

async function onImport(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (input) input.value = ''
  if (!file) return
  if (!window.confirm('导入会生成新账目，不会自动去重。继续导入？')) return
  importing.value = true
  errorText.value = ''
  notice.value = ''
  try {
    const result = await importAccountingCsv(file)
    notice.value = `已导入 ${result.imported} 笔，跳过 ${result.skipped} 笔` +
      (result.first_error ? `；${result.first_error}` : '')
    await reloadAll()
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    importing.value = false
  }
}

/** 下载导入模板（.xlsx，可直接用 Excel 填写后导入）。 */
async function downloadTemplate(): Promise<void> {
  templateBusy.value = true
  errorText.value = ''
  try {
    const blob = await downloadAccountingTemplate('xlsx')
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = 'accounting-template.xlsx'
    anchor.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
    notice.value = '导入模板已下载'
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    templateBusy.value = false
  }
}

async function exportCsv(): Promise<void> {  exporting.value = true
  errorText.value = ''
  try {
    const blob = await downloadAccountingCsv(range.value.start, range.value.end)
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `accounting-${month.value}.csv`
    anchor.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
    notice.value = 'CSV 已导出'
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    exporting.value = false
  }
}

function resetNotice(): void { notice.value = '' }

onMounted(() => { void reloadAll() })
watch(connectionEpoch, () => { void reloadAll() })
watch(typeFilter, () => { void reload() })
</script>

<template>
  <div class="accounting-page">
    <div class="page-header">
      <div class="page-header-copy">
        <div class="page-title">账本</div>
        <div class="page-desc">收支保存在后端 SQLite 账本；桌面与安卓共享同一本账，AI 可查询并按明确指令新增。</div>
      </div>
      <div class="page-header-actions">
        <button type="button" class="btn-sm btn-primary" @click="openCreate">＋ 记一笔</button>
      </div>
    </div>

    <div class="px-6 py-4">
      <div v-if="errorText" class="page-error-row mb-3">
        <ErrorBanner :message="errorText" />
        <button type="button" class="btn-sm" :disabled="loading" @click="reloadAll">
          {{ loading ? '重试中…' : '重试' }}
        </button>
      </div>
      <div v-if="notice" class="notice mb-3" role="status" @click="resetNotice">{{ notice }}</div>

      <section class="toolbar page-card" aria-label="账本筛选">
        <div class="month-switch">
          <button type="button" class="btn-sm" aria-label="上一月" @click="changeMonth(-1)">‹</button>
          <input v-model="month" type="month" aria-label="选择月份" @change="reload" />
          <button type="button" class="btn-sm" aria-label="下一月" @click="changeMonth(1)">›</button>
          <button type="button" class="btn-sm" @click="month = currentMonth(); reload()">本月</button>
        </div>
        <div class="tab-bar view-tabs">
          <button type="button" class="tab" :class="{ active: view === 'transactions' }" @click="view = 'transactions'">明细</button>
          <button type="button" class="tab" :class="{ active: view === 'stats' }" @click="view = 'stats'">统计</button>
        </div>
        <div class="tools">
          <select v-model="typeFilter" aria-label="收支类型筛选" @change="reload">
            <option value="">全部收支</option>
            <option value="EXPENSE">支出</option>
            <option value="INCOME">收入</option>
          </select>
          <form class="search" @submit.prevent="applySearch">
            <input v-model="searchInput" placeholder="搜索备注" aria-label="搜索备注" />
            <button type="submit" class="btn-sm">搜索</button>
          </form>
          <button type="button" class="btn-sm" @click="showCategories = true">分类</button>
          <button type="button" class="btn-sm" :disabled="templateBusy" @click="downloadTemplate">{{ templateBusy ? '下载中…' : '下载导入模板' }}</button>
          <button type="button" class="btn-sm" :disabled="importing" @click="fileInput?.click()">{{ importing ? '导入中…' : '导入 CSV/Excel' }}</button>
          <button type="button" class="btn-sm" :disabled="exporting" @click="exportCsv">{{ exporting ? '导出中…' : '导出' }}</button>
          <input ref="fileInput" type="file" accept=".csv,.xlsx,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" class="hidden-input" aria-label="导入账目 CSV 或 Excel" @change="onImport" />
        </div>
      </section>

      <section class="summary-grid" aria-label="月度收支总览">
        <div class="summary-card"><span>支出</span><strong class="expense">{{ stats ? formatMinor(stats.expense_total_minor, true) : '—' }}</strong></div>
        <div class="summary-card"><span>收入</span><strong class="income">{{ stats ? formatMinor(stats.income_total_minor, true) : '—' }}</strong></div>
        <div class="summary-card"><span>结余</span><strong>{{ stats ? formatMinor(stats.balance_minor, true) : '—' }}</strong></div>
      </section>

      <div v-if="loading" class="loading-skeleton page-card" data-testid="accounting-loading" aria-hidden="true">
        <div class="loading-skeleton-line"></div>
        <div class="loading-skeleton-line"></div>
        <div class="loading-skeleton-line"></div>
      </div>
      <div v-else-if="!transactions.length && view === 'transactions'" class="page-state" data-testid="accounting-empty">
        <strong>{{ errorText ? '账目没有加载出来' : '这个月还没有账目' }}</strong>
        <span>{{ errorText ? '可以点上方「重试」重新读取。' : '记下第一笔，或从 CSV / Excel 导入已有账目。' }}</span>
        <div v-if="!errorText" class="page-state-actions">
          <button type="button" class="btn-sm btn-primary" @click="openCreate">＋ 记一笔</button>
        </div>
      </div>

      <section v-else-if="view === 'transactions'" class="ledger page-card" aria-label="账目明细">
        <div class="list-head">
          <span>{{ monthLabel(month) }} · 共 {{ total }} 笔</span>
          <span>已显示 {{ transactions.length }} 笔 · 金额</span>
        </div>
        <article v-for="txn in transactions" :key="txn.id" class="txn-row">
          <div class="txn-main">
            <div class="txn-title">{{ txn.category_name || '其它' }}<small>{{ categoryName(txn) }}</small></div>
            <div class="txn-meta"><time :datetime="txn.date">{{ txn.date }}</time><span v-if="txn.note">{{ txn.note }}</span></div>
          </div>
          <strong :class="txn.type.toLowerCase()">{{ signedMinor(txn.amount_minor, txn.type) }}</strong>
          <div class="row-actions">
            <button type="button" class="link" @click="openEdit(txn)">编辑</button>
            <button type="button" class="link danger" @click="remove(txn)">删除</button>
          </div>
        </article>
        <div v-if="hasMore" class="load-more">
          <button type="button" class="btn-sm" :disabled="loadingMore" @click="loadMore">
            {{ loadingMore ? '加载中…' : '加载更多' }}
          </button>
        </div>
      </section>

      <section v-else class="stats-layout">
        <div class="page-card chart-card">
          <div class="page-card-head"><h2 class="page-card-title">每日趋势</h2></div>
          <MiniBarChart v-if="dailyItems.length" :items="dailyItems" label="每日收支合计（元）" :height="150" />
          <p v-else class="page-state page-state--plain">本月暂无趋势数据。</p>
        </div>
        <div class="page-card category-card">
          <div class="page-card-head"><h2 class="page-card-title">分类排行</h2></div>
          <p v-if="!visibleCategoryTotal.length" class="page-state page-state--plain">暂无分类数据。</p>
          <div v-for="item in visibleCategoryTotal" :key="`${item.type}-${item.category_id}`" class="cat-row">
            <div class="cat-line"><span>{{ item.emoji }} {{ item.parent_name ? `${item.parent_name} / ` : '' }}{{ item.name }}</span><strong>{{ formatMinor(item.total_minor, true) }}</strong></div>
            <div class="bar-track"><div class="bar-fill" :style="{ width: `${Math.min(100, item.total_minor / Math.max(1, visibleCategoryTotal[0]?.total_minor ?? 1) * 100)}%` }"></div></div>
          </div>
        </div>
      </section>
    </div>

    <div v-if="showForm" class="modal-backdrop" @click.self="showForm = false">
      <TransactionForm :categories="categories" :transaction="editing" :default-type="typeFilter || 'EXPENSE'" @saved="onSaved" @close="showForm = false" />
    </div>
    <div v-if="showCategories" class="modal-backdrop" @click.self="showCategories = false">
      <CategoryManager :categories="categories" @changed="reloadAll" @close="showCategories = false" />
    </div>
  </div>
</template>

<style scoped>
.toolbar { display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }
.page-error-row { display: flex; align-items: flex-start; gap: 8px; }
.page-error-row :deep(.error-banner), .page-error-row > :first-child { flex: 1; min-width: 0; }
.month-switch, .tools, .search { display: flex; align-items: center; gap: .45rem; }
.month-switch input, .tools select, .search input { background: var(--input-bg); color: var(--text-body); border: 1px solid var(--border); border-radius: var(--radius-sm); padding: .42rem .55rem; }
.view-tabs { padding: 0; border-bottom: 0; }
.view-tabs .tab { padding: .45rem .8rem; }
.tools { margin-left: auto; flex-wrap: wrap; }
.btn-primary { border-color: var(--accent); background: var(--chip-accent-bg); color: var(--text-hi); }
.btn-primary:hover { background: var(--chip-accent-bg-hover); }
.hidden-input { display: none; }
.summary-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: .8rem; margin: .9rem 0; }
.summary-card { display: flex; align-items: baseline; justify-content: space-between; padding: .85rem 1rem; border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--card-bg); }
.summary-card span { color: var(--text-dim); font-size: .8rem; }
.summary-card strong { font-family: var(--font-mono); font-size: 1.15rem; }
.expense { color: var(--danger); }
.income { color: var(--success); }
.ledger { padding: .2rem 1rem; }
.list-head { display: flex; justify-content: space-between; gap: 1rem; padding: .6rem 0; color: var(--text-dim); font-size: .75rem; border-bottom: 1px solid var(--border); flex-wrap: wrap; }
.txn-row { display: grid; grid-template-columns: minmax(0, 1fr) 8rem 7rem; align-items: center; gap: .8rem; padding: .8rem 0; border-bottom: 1px solid var(--border-soft); }
.txn-row:last-child { border-bottom: 0; }
.txn-title { color: var(--text-hi); font-weight: 600; }
.txn-title small { display: block; color: var(--text-dim); font-weight: 400; font-size: .7rem; }
.txn-meta { display: flex; gap: .7rem; color: var(--text-dim); font-size: .78rem; margin-top: .2rem; overflow-wrap: anywhere; }
.txn-row strong { text-align: right; font-family: var(--font-mono); }
.row-actions { display: flex; justify-content: flex-end; gap: .6rem; }
.link { color: var(--text-dim); font-size: .78rem; }
.link:hover { color: var(--text-hi); }
.link.danger { color: var(--danger); }
.load-more { display: flex; justify-content: center; padding: .8rem 0; }
.stats-layout { display: grid; grid-template-columns: 1fr 1fr; gap: .9rem; }
.stats-layout h2 { margin: 0; }
.cat-row { margin-bottom: .8rem; }
.cat-line { display: flex; justify-content: space-between; gap: .6rem; font-size: .82rem; }
.cat-line strong { font-family: var(--font-mono); }
.bar-track { height: 5px; background: var(--bg-1); border-radius: 4px; margin-top: .35rem; overflow: hidden; }
.bar-fill { height: 100%; background: var(--accent); border-radius: 4px; }
.notice { padding: .55rem .8rem; border: 1px solid var(--accent-dim); border-radius: var(--radius-sm); color: var(--text-body); font-size: .82rem; cursor: pointer; }
.modal-backdrop { position: fixed; inset: 0; z-index: 50; background: rgba(0,0,0,.45); display: grid; place-items: center; padding: 1rem; }
@media (max-width: 1100px) { .stats-layout { grid-template-columns: 1fr; } .tools { margin-left: 0; } }
@media (max-width: 720px) {
  .summary-grid { grid-template-columns: 1fr; }
  .txn-row { grid-template-columns: minmax(0, 1fr) auto; }
  .row-actions { grid-column: 1 / -1; }
}
</style>
