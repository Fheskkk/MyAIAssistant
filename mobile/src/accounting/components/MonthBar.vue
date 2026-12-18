<script setup lang="ts">
import { ref } from 'vue'
import { monthTitle, shiftMonth } from '../format'
import MonthPickerDialog from './MonthPickerDialog.vue'

const props = defineProps<{ month: string }>()
const emit = defineEmits<{ change: [month: string] }>()
const showPicker = ref(false)
</script>

<template>
  <div class="l-month-bar">
    <button class="l-icon-btn" aria-label="上个月" @click="emit('change', shiftMonth(props.month, -1))">‹</button>
    <button class="month-title" @click="showPicker = true">{{ monthTitle(month) }}</button>
    <button class="l-icon-btn" aria-label="下个月" @click="emit('change', shiftMonth(props.month, 1))">›</button>
    <span class="spacer" />
    <slot name="trailing" />
  </div>
  <MonthPickerDialog
    v-if="showPicker" :current="month"
    @close="showPicker = false"
    @select="emit('change', $event); showPicker = false"
  />
</template>
