<script setup lang="ts">
/**
 * MiniBarChart ——零依赖自绘分桶条形图（轻量自绘、禁引图表库）。
 *
 * 纯 SVG：等宽柱 + 底部标签 + 柱顶数值；颜色只走主题 token（var(--accent) 柱、
 * var(--text-dim) 标签），双主题自动跟随。viewBox 固定、宽度 100% 自适应（窄屏缩放）。
 * 空数据 = 不渲染（调用方负责空态文案，不伪造零柱）。
 */
import { computed } from 'vue'

export interface BarItem {
  label: string
  value: number
}

const props = withDefaults(defineProps<{ items: BarItem[]; label: string; height?: number }>(), {
  height: 120,
})

const WIDTH = 320
const LABEL_H = 16
const VALUE_H = 12

const bars = computed(() => {
  const n = props.items.length
  if (n === 0) return []
  const max = Math.max(1, ...props.items.map((i) => (Number.isFinite(i.value) ? i.value : 0)))
  const slot = WIDTH / n
  const plot = props.height - LABEL_H - VALUE_H
  return props.items.map((item, idx) => {
    const v = Number.isFinite(item.value) ? Math.max(0, item.value) : 0
    const h = Math.round((v / max) * plot)
    return {
      key: `${idx}-${item.label}`,
      label: item.label,
      value: v,
      x: idx * slot + slot * 0.15,
      w: Math.max(1, slot * 0.7),
      y: VALUE_H + (plot - h),
      h,
      cx: idx * slot + slot / 2,
    }
  })
})

/** 柱数过多时标签抽稀（每 step 个显示一个，首末必显） */
const labelStep = computed(() => Math.max(1, Math.ceil(bars.value.length / 8)))
</script>

<template>
  <svg
    v-if="bars.length"
    class="mini-bar-chart"
    data-testid="mini-bar-chart"
    role="img"
    :aria-label="label"
    :viewBox="`0 0 ${WIDTH} ${height}`"
    preserveAspectRatio="none"
  >
    <g v-for="(b, i) in bars" :key="b.key">
      <rect class="mini-bar" :x="b.x" :y="b.y" :width="b.w" :height="b.h" rx="2">
        <title>{{ b.label }}：{{ b.value }}</title>
      </rect>
      <text
        v-if="i % labelStep === 0 || i === bars.length - 1"
        class="mini-bar-label"
        :x="b.cx"
        :y="height - 4"
        text-anchor="middle"
      >
        {{ b.label }}
      </text>
      <text v-if="b.value > 0 && bars.length <= 12" class="mini-bar-value" :x="b.cx" :y="b.y - 2" text-anchor="middle">
        {{ b.value }}
      </text>
    </g>
  </svg>
</template>

<style scoped>
.mini-bar-chart {
  width: 100%;
  height: auto;
  display: block;
}
.mini-bar {
  fill: var(--accent);
  opacity: 0.85;
}
.mini-bar-label,
.mini-bar-value {
  fill: var(--text-dim);
  font-size: 9px;
  font-family: var(--font-mono);
}
</style>
