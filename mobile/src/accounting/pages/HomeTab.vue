<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { categories, monthSummary, refreshAccountingData } from '../../stores/accounting'
import {
  type HomeFilter, type HomeItem, homeEndReached, homeError, homeFilter,
  homeItems, homeLoading, homeLoadingMore, loadMoreHome, resetHome,
  setHomeViewport, toggleMonth, toggleYear,
} from '../home'
import { formatMinor, dayLabel } from '../format'
import EmojiBadge from '../components/EmojiBadge.vue'
import FilterSheet from '../components/FilterSheet.vue'

const emit = defineEmits<{
  add: []
  edit: [id: string]
  locateConsumed: []
}>()

const showFilter = ref(false)
const retrying = ref(false)
const scrollEl = ref<HTMLElement | null>(null)
const categoryById = computed(() => new Map(categories.value.map((item) => [item.id, item])))
const filterActive = computed(() => {
  const filter = homeFilter.value
  return !!filter.type || !!filter.keyword || filter.categoryIds !== null
})
const monthExpense = computed(() => monthSummary.value?.expense_total_minor ?? 0)
const monthIncome = computed(() => monthSummary.value?.income_total_minor ?? 0)

let resizeObserver: ResizeObserver | null = null

onMounted(() => {
  void resetHome()
  if (scrollEl.value) {
    setHomeViewport(scrollEl.value.clientHeight)
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(() => {
        if (scrollEl.value) setHomeViewport(scrollEl.value.clientHeight)
      })
      resizeObserver.observe(scrollEl.value)
    }
  }
})

const pendingLocate = ref('')
watch(homeItems, async () => {
  await nextTick()
  if (!pendingLocate.value) return
  const target = pendingLocate.value
  const day = Array.from(document.querySelectorAll<HTMLElement>('[data-day-date]'))
    .find((node) => node.dataset.dayDate === target)
  if (day) {
    pendingLocate.value = ''
    day.scrollIntoView({ block: 'start' })
    emit('locateConsumed')
  }
})

function onScroll(event: Event): void {
  const el = event.target as HTMLElement
  if (el.scrollHeight - el.scrollTop - el.clientHeight < 240) void loadMoreHome()
}

function applyFilter(filter: HomeFilter): void {
  showFilter.value = false
  void resetHomeWith(filter)
}

async function resetHomeWith(filter: HomeFilter): Promise<void> {
  homeFilter.value = filter
  if (scrollEl.value) scrollEl.value.scrollTop = 0
  await resetHome()
}

async function retryLoad(): Promise<void> {
  if (retrying.value) return
  retrying.value = true
  try {
    await refreshAccountingData()
  } finally {
    retrying.value = false
  }
}

function emojiFor(id: string): string {
  return categoryById.value.get(id)?.emoji || '✨'
}

function dayTotal(expense: bigint, income: bigint): string {
  const parts: string[] = []
  if (expense > 0n) parts.push(`支出 ${formatMinor(expense, { grouped: true })}`)
  if (income > 0n) parts.push(`收入 ${formatMinor(income, { grouped: true })}`)
  return parts.join(' · ')
}

function monthTotal(item: Extract<HomeItem, { kind: 'month' }>): string {
  return dayTotal(item.expenseMinor, item.incomeMinor)
}

defineExpose({
  locate(date: string) {
    pendingLocate.value = date
    void nextTick(() => {
      const day = Array.from(document.querySelectorAll<HTMLElement>('[data-day-date]'))
        .find((node) => node.dataset.dayDate === date)
      if (day) {
        pendingLocate.value = ''
        day.scrollIntoView({ block: 'start' })
      }
    })
  },
  refresh() {
    void resetHome()
  },
  openFilter() {
    showFilter.value = true
  },
  closeOverlay(): boolean {
    if (!showFilter.value) return false
    showFilter.value = false
    return true
  },
})
</script>

<template>
  <section class="l-page">
    <div class="l-title-row">
      <h1>明细</h1>
      <button class="l-icon-btn" aria-label="筛选" @click="showFilter = true">⌕</button>
    </div>

    <div class="l-card" style="padding:12px 0">
      <div style="font-size:11px;color:var(--l-sub);padding:0 16px 4px">本月</div>
      <div style="display:flex">
        <div style="flex:1;text-align:center">
          <div class="l-muted" style="font-size:11px">支出</div>
          <strong style="font-size:15px">{{ formatMinor(monthExpense, { grouped: true }) }}</strong>
        </div>
        <div style="flex:1;text-align:center">
          <div class="l-muted" style="font-size:11px">收入</div>
          <strong class="l-income" style="font-size:15px">{{ formatMinor(monthIncome, { grouped: true }) }}</strong>
        </div>
        <div style="flex:1;text-align:center">
          <div class="l-muted" style="font-size:11px">结余</div>
          <strong style="font-size:15px">{{ formatMinor(monthIncome - monthExpense, { grouped: true }) }}</strong>
        </div>
      </div>
    </div>

    <div v-if="filterActive" style="display:flex;align-items:center;padding:0 16px 4px;font-size:12px;color:var(--l-sub)">
      <span>已按条件筛选</span>
      <button class="l-text-btn" style="min-height:30px" @click="resetHomeWith({ type: '', keyword: '', categoryIds: null })">清除</button>
    </div>
    <div
      v-if="homeError" class="l-error" role="alert"
      data-testid="accounting-home-error"
      style="display:flex;align-items:center;gap:8px"
    >
      <span style="flex:1;min-width:0">{{ homeError }}</span>
      <button
        type="button" class="l-text-btn" data-testid="accounting-home-retry"
        :disabled="retrying" @click="retryLoad"
      >{{ retrying ? '重试中…' : '重试' }}</button>
    </div>

    <div ref="scrollEl" class="l-scroll" @scroll="onScroll">
      <div v-if="homeLoading && !homeItems.length" class="l-empty">加载中…</div>
      <div v-else-if="!homeItems.length && homeEndReached" class="l-empty">
        <span class="emoji">{{ filterActive ? '🔍' : '🧾' }}</span>
        <span>{{ filterActive ? '没有符合条件的记录' : '还没有记录' }}</span>
        <button v-if="filterActive" class="l-primary-btn" @click="resetHomeWith({ type: '', keyword: '', categoryIds: null })">清除筛选</button>
        <button v-else class="l-primary-btn" @click="emit('add')">记一笔</button>
      </div>

      <template v-for="item in homeItems" :key="item.kind === 'year' ? `y-${item.year}` : item.kind === 'month' ? `m-${item.month}` : `d-${item.section.date}`">
        <button
          v-if="item.kind === 'year'" type="button"
          style="width:100%;display:flex;align-items:center;padding:10px 20px;font-size:15px;font-weight:700"
          @click="toggleYear(item.year)"
        >
          <span style="flex:1;text-align:left">{{ item.year }}年</span>
          <span class="l-muted">{{ item.expanded ? '⌄' : '›' }}</span>
        </button>
        <button
          v-else-if="item.kind === 'month'" type="button"
          style="width:100%;display:flex;align-items:center;gap:6px;padding:4px 20px;font-size:14px;font-weight:600"
          @click="toggleMonth(item.month)"
        >
          <span>{{ Number(item.month.slice(5, 7)) }}月</span>
          <span style="flex:1" />
          <span class="l-muted" style="font-size:11.5px;font-weight:400">{{ monthTotal(item) }}</span>
          <span class="l-muted">{{ item.expanded ? '⌄' : '›' }}</span>
        </button>
        <article
          v-else :data-day-date="item.section.date" class="l-card"
          style="padding:0;margin-bottom:6px;scroll-margin-top:8px"
        >
          <div style="display:flex;padding:10px 16px 2px;font-size:12px;color:var(--l-sub)">
            <span>{{ dayLabel(item.section.date) }}</span>
            <span style="flex:1" />
            <span>{{ dayTotal(item.section.expenseMinor, item.section.incomeMinor) }}</span>
          </div>
          <button
            v-for="txn in item.section.rows" :key="txn.id" type="button"
            style="width:100%;display:flex;align-items:center;gap:12px;padding:8px 16px;text-align:left"
            @click="emit('edit', txn.id)"
          >
            <EmojiBadge :emoji="emojiFor(txn.categoryId)" />
            <span style="flex:1;min-width:0">
              <strong style="display:block;font-size:14px;font-weight:500">{{ txn.categoryName }}</strong>
              <small v-if="txn.note" class="l-muted" style="display:block;font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{{ txn.note }}</small>
            </span>
            <strong :class="txn.isExpense ? '' : 'l-income'" style="font-size:15px;font-weight:600">
              {{ txn.isExpense ? '-' : '+' }}¥{{ formatMinor(txn.amountMinor, { grouped: true }) }}
            </strong>
          </button>
        </article>
      </template>

      <div v-if="homeItems.length" class="l-faint" style="text-align:center;font-size:12px;padding:16px">
        {{ homeLoadingMore ? '加载中…' : homeEndReached ? '已经到底了' : '上滑加载更多' }}
      </div>
    </div>

    <button class="l-fab" @click="emit('add')">＋ 记一笔</button>
    <FilterSheet
      v-if="showFilter" :categories="categories" :initial="homeFilter"
      @close="showFilter = false" @apply="applyFilter"
    />
  </section>
</template>
