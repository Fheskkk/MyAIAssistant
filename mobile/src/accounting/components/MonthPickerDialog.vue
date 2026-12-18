<script setup lang="ts">
import { ref } from 'vue'
import { monthTitle } from '../format'

const props = defineProps<{ current: string }>()
const emit = defineEmits<{ select: [month: string]; close: [] }>()
const [yearPart] = props.current.split('-').map(Number)
const year = ref(yearPart)

function pick(month: number): void {
  emit('select', `${year.value}-${String(month).padStart(2, '0')}`)
}
</script>

<template>
  <div class="l-dialog-wrap" @click.self="emit('close')">
    <section class="l-dialog" role="dialog" aria-modal="true" aria-label="选择月份">
      <h3 style="margin:0;font-size:16px">选择月份</h3>
      <div class="l-month-bar" style="margin-top:8px">
        <button class="l-icon-btn" aria-label="上一年" @click="year -= 1">‹</button>
        <strong style="flex:1;text-align:center;font-size:17px">{{ year }}年</strong>
        <button class="l-icon-btn" aria-label="下一年" @click="year += 1">›</button>
      </div>
      <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:8px">
        <button
          v-for="month in 12" :key="month" type="button"
          :style="{
            minHeight: '42px', borderRadius: '12px',
            background: current === `${year}-${String(month).padStart(2, '0')}`
              ? 'var(--l-primary)' : 'var(--l-surface-variant)',
            color: current === `${year}-${String(month).padStart(2, '0')}`
              ? '#fff' : 'var(--l-ink)', fontWeight: 600,
          }"
          @click="pick(month)"
        >{{ month }}月</button>
      </div>
      <p class="l-faint" style="font-size:11px;margin:12px 0 0">当前：{{ monthTitle(current) }}</p>
      <div style="text-align:right;margin-top:8px">
        <button class="l-text-btn" @click="emit('close')">关闭</button>
      </div>
    </section>
  </div>
</template>
