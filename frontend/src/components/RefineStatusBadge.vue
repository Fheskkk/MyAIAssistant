<script setup lang="ts">
/**
 * RefineStatusBadge —— 顶栏提炼状态徽标。
 *
 * 只在后台提炼运行/等待/异常时出现；共享 refineStatus 单例轮询。
 * 点击进入设置 → 后台监测查看每个管道详情。
 */
import { computed, onMounted, onUnmounted } from 'vue'
import { RouterLink } from 'vue-router'
import {
  refineStatus,
  subscribeRefineStatus,
  unsubscribeRefineStatus,
} from '../stores/refineStatus'

const LABELS: Record<string, string> = {
  soul: '灵魂提炼',
}
const STATE_LABELS: Record<string, string> = {
  idle: '空闲', running: '运行中', waiting: '等待中', attention: '异常',
}

interface ActiveView {
  state: string
  text: string
  percent: number | null
  detail: string
}

const active = computed<ActiveView | null>(() => {
  const entries = Object.entries(refineStatus.value?.pipelines ?? {})
  const pick = entries.find(([, p]) => p.state === 'running')
    ?? entries.find(([, p]) => p.state === 'waiting')
    ?? entries.find(([, p]) => p.state === 'attention')
  if (!pick) return null
  const [key, pipeline] = pick
  const label = LABELS[key] ?? key
  const percent = pipeline.state === 'running' && pipeline.total && pipeline.total > 0
    ? Math.min(100, Math.round((pipeline.processed / pipeline.total) * 100))
    : null
  let text = `${label}异常`
  if (pipeline.state === 'running') {
    text = pipeline.total ? `${label} ${pipeline.processed}/${pipeline.total}` : `${label}进行中`
  } else if (pipeline.state === 'waiting') {
    text = `${label}等待中`
  }
  const detail = entries.map(([name, item]) => {
    const progress = item.total ? `${item.processed}/${item.total}` : String(item.processed)
    const tail = item.error ? ` · ${item.error}` : item.message ? ` · ${item.message}` : ''
    return `${LABELS[name] ?? name}：${STATE_LABELS[item.state] ?? item.state} ${progress}${tail}`
  }).join('\n')
  return { state: pipeline.state, text, percent, detail }
})

onMounted(subscribeRefineStatus)
onUnmounted(unsubscribeRefineStatus)
</script>

<template>
  <RouterLink
    v-if="active"
    to="/settings/monitor"
    class="refine-badge"
    :class="`is-${active.state}`"
    :title="active.detail"
    :aria-label="`后台提炼：${active.text}`"
    data-testid="refine-status-badge"
  >
    <span class="refine-spinner" aria-hidden="true"></span>
    <span class="refine-text">{{ active.text }}</span>
    <span v-if="active.percent !== null" class="refine-track" aria-hidden="true">
      <span class="refine-fill" :style="{ width: `${active.percent}%` }"></span>
    </span>
  </RouterLink>
</template>

<style scoped>
.refine-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 220px;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
  font-size: 11px;
  text-decoration: none;
  white-space: nowrap;
}
.refine-badge.is-attention {
  border-color: var(--warn);
  color: var(--warn);
}
.refine-text {
  overflow: hidden;
  text-overflow: ellipsis;
}
.refine-spinner {
  width: 9px;
  height: 9px;
  flex: none;
  border-radius: 50%;
  border: 2px solid var(--border-soft);
  border-top-color: var(--accent);
  animation: refine-spin 0.9s linear infinite;
}
.is-attention .refine-spinner {
  animation: none;
  border-color: var(--warn);
  background: var(--warn);
}
.is-waiting .refine-spinner {
  animation-duration: 2.4s;
}
.refine-track {
  width: 42px;
  height: 3px;
  flex: none;
  overflow: hidden;
  border-radius: 999px;
  background: var(--border-soft);
}
.refine-fill {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
  transition: width 0.4s ease;
}
@keyframes refine-spin {
  to { transform: rotate(360deg); }
}
</style>
