<script setup lang="ts">
withDefaults(defineProps<{ emoji: string; size?: number }>(), { size: 38 })
</script>

<template>
  <span
    class="l-emoji-badge"
    :style="{ width: `${size}px`, height: `${size}px`, borderRadius: `${Math.max(9, size * 0.32)}px`, fontSize: `${size * 0.5}px` }"
  >{{ emoji || '✨' }}</span>
</template>
