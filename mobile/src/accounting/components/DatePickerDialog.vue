<script setup lang="ts">
import { computed, ref } from 'vue'
import { isoDate, monthRange, monthTitle } from '../format'

const props = defineProps<{ date: string }>()
const emit = defineEmits<{ close: []; select: [date: string] }>()
const [year, month] = props.date.split('-').map(Number)
const viewYear = ref(year)
const viewMonth = ref(month)
const selected = ref(props.date)

const days = computed(() => {
  const first = isoDate(viewYear.value, viewMonth.value - 1, 1)
  const leading = new Date(viewYear.value, viewMonth.value - 1, 1).getDay()
  const total = Number(monthRange(`${viewYear.value}-${String(viewMonth.value).padStart(2, '0')}`)
    .end.slice(8, 10))
  return { first, leading, total }
})

function shift(delta: number): void {
  const next = new Date(viewYear.value, viewMonth.value - 1 + delta, 1)
  viewYear.value = next.getFullYear()
  viewMonth.value = next.getMonth() + 1
}

function pick(day: number): void {
  selected.value = isoDate(viewYear.value, viewMonth.value - 1, day)
}
</script>

<template>
  <div class="l-dialog-wrap" @click.self="emit('close')">
    <section class="l-dialog" role="dialog" aria-modal="true" aria-label="选择日期">
      <h3 style="margin:0;font-size:16px">选择日期</h3>
      <div class="l-month-bar">
        <button class="l-icon-btn" aria-label="上个月" @click="shift(-1)">‹</button>
        <strong style="flex:1;text-align:center">{{ monthTitle(`${viewYear}-${String(viewMonth).padStart(2, '0')}`) }}</strong>
        <button class="l-icon-btn" aria-label="下个月" @click="shift(1)">›</button>
      </div>
      <div class="week-row"><span v-for="w in ['日', '一', '二', '三', '四', '五', '六']" :key="w">{{ w }}</span></div>
      <div class="day-grid">
        <span v-for="n in days.leading" :key="`blank-${n}`" />
        <button
          v-for="day in days.total" :key="day" type="button"
          :class="{ active: selected === isoDate(viewYear, viewMonth - 1, day) }"
          @click="pick(day)"
        >{{ day }}</button>
      </div>
      <div style="display:flex;justify-content:flex-end;gap:6px;margin-top:12px">
        <button class="l-text-btn" @click="emit('close')">取消</button>
        <button class="l-text-btn" @click="emit('select', selected)">确定</button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.week-row, .day-grid { display: grid; grid-template-columns: repeat(7, 1fr); text-align: center; }
.week-row span { font-size: 11px; color: var(--l-faint); padding: 4px 0; }
.day-grid button { min-height: 38px; border-radius: 10px; font-size: 13px; }
.day-grid button.active { background: var(--l-primary); color: #fff; font-weight: 700; }
@media (prefers-color-scheme: dark) { .day-grid button.active { color: #0b1f3d; } }
</style>
