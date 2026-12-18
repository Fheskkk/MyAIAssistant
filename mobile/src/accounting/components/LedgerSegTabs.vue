<script setup lang="ts">
defineProps<{ options: string[]; selected: number; filled?: boolean }>()
const emit = defineEmits<{ select: [index: number] }>()
</script>

<template>
  <div class="l-seg" :class="{ filled }">
    <button
      v-for="(option, index) in options" :key="option" type="button"
      :class="{ active: selected === index }" @click="emit('select', index)"
    >{{ option }}</button>
  </div>
</template>
