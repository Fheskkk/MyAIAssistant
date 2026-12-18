<script setup lang="ts">
// 全局复用错误条（error-banner = 可见错误态，"不白屏不静默"）。
// 样式入 token 族——.error-banner 约定（danger 描边 +
// 玻璃面）在 style.css，各视图内联错误展示区与全局同款同构。
defineProps<{ message: string }>()
</script>

<template>
  <div v-if="message" data-testid="error-banner" role="alert" class="error-banner">
    {{ message }}
  </div>
</template>
