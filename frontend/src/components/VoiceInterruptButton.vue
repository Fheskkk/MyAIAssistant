<script setup lang="ts">
/**
 * 语音插话入口。
 * - visible：有在播语音或运行中时出现；
 * - pending：已发打断、等待服务端 user_activity 确认 → 禁用并显示「打断中…」；
 * - 未确认前不显示「已打断」（取消被接受只认下行确认）。
 */
defineProps<{ visible: boolean; pending: boolean }>()
defineEmits<{ interrupt: [] }>()
</script>

<template>
  <button
    v-if="visible"
    type="button"
    class="chat-interrupt-btn"
    data-testid="chat-interrupt-speech"
    :disabled="pending"
    :aria-label="pending ? '正在打断语音' : '打断语音'"
    @click="$emit('interrupt')"
  >
    {{ pending ? '打断中…' : '打断' }}
  </button>
</template>

<style scoped>
.chat-interrupt-btn {
  flex-shrink: 0;
  font-size: 12px;
  padding: 6px 14px;
  border-radius: 8px;
  border: 1px solid var(--btn-border);
  background: var(--btn-bg);
  color: var(--btn-text);
  cursor: pointer;
}
.chat-interrupt-btn:hover:not(:disabled) {
  border-color: var(--btn-hover-border);
  background: var(--btn-hover-bg);
  color: var(--btn-hover-text);
}
.chat-interrupt-btn:disabled {
  opacity: 0.55;
  cursor: progress;
}
</style>
