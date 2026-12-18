<script setup lang="ts">
import { computed } from 'vue'
import { formatMinor } from '../format'
import type { CategoryShare } from '../stats'

const props = defineProps<{ shares: CategoryShare[]; total_minor: number; typeLabel: string }>()
const colors = [
  'var(--l-chart-1)', 'var(--l-chart-2)', 'var(--l-chart-3)', 'var(--l-chart-4)',
  'var(--l-chart-5)', 'var(--l-chart-6)', 'var(--l-chart-7)', 'var(--l-chart-8)',
]
const circumference = 2 * Math.PI * 51
const segments = computed(() => {
  let consumed = 0
  return props.shares.map((share, index) => {
    const length = share.share * circumference
    const segment = {
      ...share, color: colors[index % colors.length],
      dash: `${Math.max(0, length - 2)} ${circumference - Math.max(0, length - 2)}`,
      offset: -consumed,
    }
    consumed += length
    return segment
  })
})
</script>

<template>
  <div class="donut-card l-card">
    <div class="l-card-title">分类占比</div>
    <div class="donut-row">
      <div class="donut">
        <svg viewBox="0 0 128 128" width="128" height="128" role="img" aria-label="分类占比环形图">
          <circle cx="64" cy="64" r="51" fill="none" stroke="var(--l-line)" stroke-width="22" />
          <circle
            v-for="segment in segments" :key="segment.category_id"
            cx="64" cy="64" r="51" fill="none" :stroke="segment.color" stroke-width="22"
            :stroke-dasharray="segment.dash" :stroke-dashoffset="segment.offset"
            transform="rotate(-90 64 64)"
          />
        </svg>
        <div class="donut-center">
          <strong>{{ formatMinor(total_minor, { symbol: true }) }}</strong>
          <span>本月{{ typeLabel }}</span>
        </div>
      </div>
      <div class="legend">
        <div v-for="(share, index) in shares.slice(0, 7)" :key="share.category_id" class="legend-row">
          <i :style="{ background: colors[index % colors.length] }" />
          <span class="name">{{ share.name }}</span>
          <strong>{{ Math.floor(share.share * 100) }}%</strong>
          <small>{{ formatMinor(share.total_minor) }}</small>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.donut-row { display: flex; align-items: center; margin-top: 10px; }
.donut { position: relative; width: 128px; height: 128px; flex: none; }
.donut-center {
  position: absolute; inset: 0; display: flex; flex-direction: column;
  align-items: center; justify-content: center; pointer-events: none;
}
.donut-center strong { font-size: 13px; }
.donut-center span { font-size: 10px; color: var(--l-sub); }
.legend { flex: 1; min-width: 0; padding-left: 14px; display: grid; gap: 4px; }
.legend-row { display: flex; align-items: center; gap: 5px; font-size: 11.5px; min-width: 0; }
.legend-row i { width: 9px; height: 9px; border-radius: 3px; flex: none; }
.legend-row .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.legend-row strong { margin-left: auto; font-size: 11.5px; }
.legend-row small { color: var(--l-sub); font-size: 11px; }
@media (max-width: 380px) {
  .donut { width: 108px; height: 108px; }
  .legend { padding-left: 8px; }
  .legend-row small { display: none; }
}
</style>
