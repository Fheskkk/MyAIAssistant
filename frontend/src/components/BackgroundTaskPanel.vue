<script setup lang="ts">
/**
 * 后台任务面板。
 *
 * 数据只来自 GET /tasks 的真实状态；不轮询虚构进度、不展示内部执行体名称。
 * 取消按钮：POST accepted 后仍显示「取消中…」，只有任务查询返回 cancelled
 * 才显示「已取消」。结果正文由主对话层统一交付，不在面板重复发言。
 */
import { onMounted, ref, watch } from 'vue'
import {
  apiRequest,
  type BackgroundTaskDto,
} from '../api/client'
import { connectionEpoch } from '../stores/connectionEpoch'

const props = defineProps<{ sessionId?: string }>()

const tasks = ref<BackgroundTaskDto[]>([])
const loading = ref(false)
const error = ref('')
const pending = ref<Record<string, boolean>>({})

const STATE_LABELS: Record<string, string> = {
  queued: '排队中',
  running: '执行中',
  waiting_for_input: '等待输入',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

function stateLabel(state: string): string {
  return STATE_LABELS[state] ?? state
}

function isTerminal(state: string): boolean {
  return state === 'succeeded' || state === 'failed' || state === 'cancelled'
}

function canCancel(state: string): boolean {
  return state === 'queued' || state === 'running' || state === 'waiting_for_input'
}

function isPending(taskId: string): boolean {
  return pending.value[taskId] === true
}

function deliveryLabel(task: BackgroundTaskDto): string {
  if (!isTerminal(task.state)) return ''
  const labels: Record<string, string> = {
    pending: '待对话处理',
    delivering: '待对话处理',
    delivered: '已交付',
    suppressed: '已忽略',
  }
  return labels[task.delivery_state] ?? ''
}

async function refresh(): Promise<void> {
  const epoch = connectionEpoch.value
  loading.value = true
  error.value = ''
  try {
    const query = props.sessionId
      ? `?session_id=${encodeURIComponent(props.sessionId)}`
      : ''
    const data = await apiRequest<{ tasks?: BackgroundTaskDto[] }>(
      'GET',
      `tasks${query}`,
    )
    if (epoch !== connectionEpoch.value) return // 旧档案迟到列表作废
    const rows = Array.isArray(data?.tasks) ? data.tasks : []
    tasks.value = rows
    const next: Record<string, boolean> = {}
    for (const [taskId, value] of Object.entries(pending.value)) {
      const task = rows.find((item) => item.task_id === taskId)
      if (value && task && !isTerminal(task.state)) next[taskId] = true
    }
    pending.value = next
  } catch (err) {
    if (epoch !== connectionEpoch.value) return
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (epoch === connectionEpoch.value) loading.value = false
  }
}

async function onCancel(taskId: string): Promise<void> {
  if (isPending(taskId)) return
  const epoch = connectionEpoch.value
  pending.value = { ...pending.value, [taskId]: true }
  error.value = ''
  try {
    await apiRequest('POST', `tasks/${encodeURIComponent(taskId)}/cancel`)
    if (epoch !== connectionEpoch.value) return
    await refresh()
  } catch (err) {
    if (epoch !== connectionEpoch.value) return
    const next = { ...pending.value }
    delete next[taskId]
    pending.value = next
    error.value = err instanceof Error ? err.message : String(err)
  }
}

onMounted(refresh)

// 切换连接档案 → 旧任务列表/取消态清零，并按新档案重新查询。
watch(connectionEpoch, () => {
  tasks.value = []
  pending.value = {}
  error.value = ''
  void refresh()
})

defineExpose({ refresh })
</script>

<template>
  <section class="background-task-panel" data-testid="background-task-panel">
    <header class="task-panel-head">
      <h2 class="task-panel-title">接力任务</h2>
      <button
        type="button"
        class="task-refresh"
        data-testid="task-refresh"
        :disabled="loading"
        @click="refresh()"
      >
        刷新
      </button>
    </header>

    <p v-if="error" class="task-error" role="alert">{{ error }}</p>
    <p v-else-if="loading && tasks.length === 0" class="task-empty">加载中…</p>
    <p v-else-if="tasks.length === 0" class="task-empty">暂无接力任务</p>

    <ul v-else class="task-list">
      <li
        v-for="task in tasks"
        :key="task.task_id"
        class="task-item"
        data-testid="task-item"
      >
        <div class="task-row">
          <span class="task-title">{{ task.title }}</span>
          <span class="task-state" :class="`state-${task.state}`">
            {{ stateLabel(task.state) }}
          </span>
        </div>
        <div class="task-meta">
          <span v-if="!isTerminal(task.state)" class="task-accepted" data-testid="task-accepted-badge">
            接力中
          </span>
          <span v-if="task.progress" class="task-progress">{{ task.progress }}</span>
          <span v-if="deliveryLabel(task)" class="task-delivery">{{ deliveryLabel(task) }}</span>
        </div>
        <p v-if="task.error" class="task-item-error">{{ task.error }}</p>
        <button
          v-if="canCancel(task.state)"
          type="button"
          class="task-cancel"
          data-testid="task-cancel"
          :disabled="isPending(task.task_id)"
          @click="onCancel(task.task_id)"
        >
          {{ isPending(task.task_id) ? '取消中…' : '取消' }}
        </button>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.background-task-panel {
  flex-shrink: 0;
  max-height: 220px;
  overflow-y: auto;
  border-bottom: 1px solid var(--border);
  padding: 10px 24px 12px;
  background: var(--glass-bg);
}
.task-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}
.task-panel-title {
  font-size: 12px;
  color: var(--text-dim);
  letter-spacing: 0.08em;
}
.task-refresh,
.task-cancel {
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 8px;
  border: 1px solid var(--btn-border);
  background: var(--btn-bg);
  color: var(--btn-text);
  cursor: pointer;
}
.task-refresh:disabled,
.task-cancel:disabled {
  opacity: 0.55;
  cursor: progress;
}
.task-empty,
.task-error {
  font-size: 12px;
  color: var(--text-dim);
}
.task-error {
  color: var(--danger, #d45757);
}
.task-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.task-item {
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 8px 10px;
  font-size: 12px;
}
.task-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.task-title {
  color: var(--text);
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.task-state {
  color: var(--text-dim);
}
.state-running,
.state-queued {
  color: var(--accent, #58a6ff);
}
.state-failed {
  color: var(--danger, #d45757);
}
.task-meta {
  display: flex;
  gap: 10px;
  margin-top: 4px;
  color: var(--text-dim);
}
.task-accepted {
  font-size: 11px;
  color: var(--text-dim);
}
.task-item-error {
  margin-top: 4px;
  color: var(--danger, #d45757);
}
.task-cancel {
  margin-top: 6px;
}
</style>
