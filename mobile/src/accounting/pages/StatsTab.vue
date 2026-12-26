<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { AccountingType } from '../../api/accounting'
import { getStats } from '../../api/accounting'
import { refreshAccountingData, revision } from '../../stores/accounting'
import { currentMonth, formatMinor, monthRange } from '../format'
import { categoryShares, dailyBars } from '../stats'
import MonthBar from '../components/MonthBar.vue'
import LedgerSegTabs from '../components/LedgerSegTabs.vue'
import DonutChart from '../components/DonutChart.vue'
import TrendChart from '../components/TrendChart.vue'
import CategoryRank from '../components/CategoryRank.vue'

const emit = defineEmits<{ openDay: [date: string] }>()
const month = ref(currentMonth())
const type = ref<AccountingType>('EXPENSE')
const data = ref<Awaited<ReturnType<typeof getStats>> | null>(null)
const loading = ref(false)
const errorText = ref('')
let serial = 0

const range = computed(() => monthRange(month.value))
const sharesData = computed(() => categoryShares(data.value, type.value))
const bars = computed(() => dailyBars(data.value, type.value))

async function load(): Promise<void> {
  const requestId = ++serial
  loading.value = true
  errorText.value = ''
  try {
    const result = await getStats(range.value.start, range.value.end)
    if (requestId === serial) data.value = result
  } catch (e) {
    if (requestId === serial) errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (requestId === serial) loading.value = false
  }
}

watch([month, type], load)
watch(revision, load)
void load()

function retryLoad(): void {
  void refreshAccountingData()
}
</script>

<template>
  <section class="l-page">
    <MonthBar :month="month" @change="month = $event" />
    <div style="display:flex;align-items:center;gap:10px;padding:0 16px">
      <LedgerSegTabs
        class="type-tabs" :options="['支出', '收入']"
        :selected="type === 'EXPENSE' ? 0 : 1"
        @select="type = $event === 0 ? 'EXPENSE' : 'INCOME'"
      />
      <span v-if="data" class="l-muted" style="font-size:12px;white-space:nowrap">
        <template v-if="type === 'EXPENSE'">收入 {{ formatMinor(data.income_total_minor, { symbol: true }) }}</template>
        <template v-else>支出 {{ formatMinor(data.expense_total_minor, { symbol: true }) }}</template>
      </span>
    </div>
    <div
      v-if="errorText" class="l-error" role="alert"
      data-testid="accounting-stats-error"
      style="display:flex;align-items:center;gap:8px"
    >
      <span style="flex:1;min-width:0">{{ errorText }}</span>
      <button
        type="button" class="l-text-btn" data-testid="accounting-stats-retry"
        :disabled="loading" @click="retryLoad"
      >{{ loading ? '重试中…' : '重试' }}</button>
    </div>
    <div class="l-scroll" style="padding-top:8px">
      <div v-if="loading && !data" class="l-empty">加载中…</div>
      <template v-else>
        <DonutChart
          :shares="sharesData.shares" :total_minor="sharesData.totalMinor"
          :type-label="type === 'EXPENSE' ? '支出' : '收入'"
        />
        <TrendChart
          :days="bars" :month="month" :type-label="type === 'EXPENSE' ? '支出' : '收入'"
          @open-day="emit('openDay', $event)"
        />
        <CategoryRank :shares="sharesData.shares" />
      </template>
    </div>
  </section>
</template>

<style scoped>
.type-tabs { flex: 1; }
</style>
