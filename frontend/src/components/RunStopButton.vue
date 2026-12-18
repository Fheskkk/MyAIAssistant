<script setup lang="ts">
/**
 * 运行停止按钮。
 * - running：可点击「停止」；
 * - stopping：禁用 +「停止中…」——HTTP accepted 后仍不得显示「已停止」；
 * - cancelled：按钮退位，显示「已停止」（只有 run_state 终态才到这里）。
 */
import type { RunPhase } from '../composables/useRunControl'

defineProps<{ phase: RunPhase }>()
defineEmits<{ stop: [] }>()
</script>

<template>
  <span v-if="phase === 'cancelled'" class="run-stopped" data-testid="run-stopped" role="status">
    已停止
  </span>
  <button
    v-else-if="phase === 'running' || phase === 'stopping'"
    type="button"
    class="chat-stop-btn"
    data-testid="chat-stop"
    :disabled="phase === 'stopping'"
    @click="$emit('stop')"
  >
    {{ phase === 'stopping' ? '停止中…' : '停止' }}
  </button>
</template>

<style scoped>
.chat-stop-btn {
  flex-shrink: 0;
  font-size: 12px;
  padding: 6px 14px;
  border-radius: 8px;
  border: 1px solid var(--btn-border);
  background: var(--btn-bg);
  color: var(--btn-text);
  cursor: pointer;
}
.chat-stop-btn:hover:not(:disabled) {
  border-color: var(--btn-hover-border);
  background: var(--btn-hover-bg);
  color: var(--btn-hover-text);
}
.chat-stop-btn:disabled {
  opacity: 0.55;
  cursor: progress;
}
.run-stopped {
  flex-shrink: 0;
  font-size: 12px;
  color: var(--text-dim);
  padding: 6px 4px;
}
</style>
