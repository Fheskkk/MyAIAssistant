<script setup lang="ts">
import { computed } from 'vue'
import { formatMinor } from '../format'
import type { CategoryShare } from '../stats'
import EmojiBadge from './EmojiBadge.vue'

const props = defineProps<{ shares: CategoryShare[] }>()
const maxTotal = computed(() => Math.max(1, ...props.shares.map((item) => item.total_minor)))
const colors = [
  'var(--l-chart-1)', 'var(--l-chart-2)', 'var(--l-chart-3)', 'var(--l-chart-4)',
  'var(--l-chart-5)', 'var(--l-chart-6)', 'var(--l-chart-7)',
]
</script>

<template>
  <div class="l-card">
    <div class="l-card-title">分类排行</div>
    <p v-if="!shares.length" class="l-muted" style="font-size:12.5px;padding:18px 0;margin:0">本月暂无数据</p>
    <div v-for="(item, index) in shares" :key="item.category_id" class="rank-row">
      <span class="rank-no">{{ index + 1 }}</span>
      <EmojiBadge :emoji="item.emoji" :size="30" />
      <div class="rank-main">
        <div class="rank-line">
          <strong>{{ item.name }}</strong>
          <strong>{{ formatMinor(item.total_minor, { symbol: true }) }}</strong>
        </div>
        <div class="track"><i :style="{ width: `${item.total_minor / maxTotal * 100}%`, background: colors[index % colors.length] }" /></div>
      </div>
      <span class="percent">{{ Math.floor(item.share * 100) }}%</span>
    </div>
    <div v-if="shares.length" class="l-faint" style="font-size:11px;margin-top:4px">
      共 {{ shares.length }} 个分类
    </div>
  </div>
</template>

<style scoped>
.rank-row { display: flex; align-items: center; gap: 10px; padding: 5px 0; }
.rank-no { width: 16px; font-size: 11px; font-weight: 700; color: var(--l-faint); }
.rank-main { flex: 1; min-width: 0; }
.rank-line { display: flex; justify-content: space-between; gap: 8px; font-size: 12.5px; }
.rank-line strong { font-weight: 500; }
.rank-line strong:last-child { font-weight: 600; }
.track { height: 5px; border-radius: 3px; background: var(--l-line); margin-top: 4px; overflow: hidden; }
.track i { display: block; height: 100%; border-radius: 3px; }
.percent { font-size: 10.5px; color: var(--l-sub); width: 34px; text-align: right; }
</style>
