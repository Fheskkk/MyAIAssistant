<script setup lang="ts">
import { computed } from 'vue'
import type { DayBar } from '../stats'

const props = defineProps<{ days: DayBar[]; month: string; typeLabel: string }>()
const emit = defineEmits<{ openDay: [date: string] }>()
const chartDays = computed(() => {
  const [year, month] = props.month.split('-').map(Number)
  const count = new Date(year, month, 0).getDate()
  const byDay = new Map(props.days.map((day) => [day.dayOfMonth, day]))
  return Array.from({ length: count }, (_, index) => {
    const day = index + 1
    return byDay.get(day) || { dayOfMonth: day, date: '', totalMinor: 0, segments: [] }
  })
})
const maxTotal = computed(() => Math.max(1, ...chartDays.value.map((day) => day.totalMinor)))
const marks = computed(() => [...new Set([1, 5, 10, 15, 20, 25, chartDays.value.length])])
const colors = [
  'var(--l-chart-1)', 'var(--l-chart-2)', 'var(--l-chart-3)', 'var(--l-chart-4)',
  'var(--l-chart-5)', 'var(--l-chart-6)', 'var(--l-chart-7)',
]

function open(day: DayBar): void {
  if (day.totalMinor > 0 && day.date) emit('openDay', day.date)
}
</script>

<template>
  <div class="l-card">
    <div class="l-card-title">每日{{ typeLabel }}</div>
    <div class="chart" aria-label="每日收支柱状图">
      <button
        v-for="day in chartDays" :key="day.dayOfMonth" type="button"
        class="day-slot" :disabled="day.totalMinor <= 0"
        :aria-label="day.date ? `${day.date}，查看当日明细` : `${day.dayOfMonth}日无记录`"
        @click="open(day)"
      >
        <span v-if="day.totalMinor > 0" class="bar" :style="{ height: `${Math.max(3, day.totalMinor / maxTotal * 100)}%` }">
          <i
            v-for="segment in day.segments" :key="segment.categoryId"
            :style="{ flexGrow: segment.share, background: colors[segment.colorIndex % colors.length] }"
          />
        </span>
      </button>
    </div>
    <div class="axis">
      <span
        v-for="mark in marks" :key="mark"
        :style="{ left: `${(mark - 0.5) / chartDays.length * 100}%` }"
      >{{ mark }}</span>
    </div>
    <div class="l-faint" style="font-size:10.5px;margin-top:4px">点柱跳转当日明细</div>
  </div>
</template>

<style scoped>
.chart {
  display: flex; align-items: flex-end; gap: 1px; height: 112px;
  padding-top: 10px; border-bottom: 1px solid var(--l-line-soft);
}
.day-slot {
  flex: 1; min-width: 0; height: 100%; display: flex;
  align-items: flex-end; justify-content: center; padding: 0;
}
.bar {
  width: calc(100% - 2px); max-width: 12px; min-height: 3px;
  display: flex; flex-direction: column-reverse; overflow: hidden;
  border-radius: 2.5px; background: var(--l-line);
}
.bar i { display: block; width: 100%; min-height: 1px; }
.axis { position: relative; height: 15px; margin-top: 2px; }
.axis span {
  position: absolute; transform: translateX(-50%);
  font-size: 9px; color: var(--l-faint);
}
</style>
