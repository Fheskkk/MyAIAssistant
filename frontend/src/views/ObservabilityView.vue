<script setup lang="ts">
/**
 * ObservabilityView（observability）——观测看板。
 *
 * 定时任务运行区接后端 GET /monitor/tasks（只读）：展示触发时间、意图引用、
 * state/verdict、轮次/预算、model 与结果引用；不展示 prompt/instruction/
 * context/summary 等私有上下文。其余请求/工具指标仍为占位（后端无对应端点）。
 */
import { onMounted, ref, watch } from 'vue'
import { apiRequest } from '../api/client'
import ErrorBanner from '../components/ErrorBanner.vue'
import { connectionEpoch } from '../stores/connectionEpoch'

interface TaskRun {
  ts: string
  triggered_at?: string | null
  fire_at?: string | null
  intention_ref?: string | null
  state?: string | null
  verdict?: string | null
  rounds_used?: number | null
  max_rounds?: number | null
  model?: string | null
  result_ref?: string | null
  duration_ms?: number | null
  reason?: string | null
}

interface TasksBody {
  total: number
  runs: TaskRun[]
  source_present?: boolean
}

const loading = ref(true)
const error = ref('')
const runs = ref<TaskRun[]>([])
const total = ref(0)

const STATE_LABELS: Record<string, string> = {
  running: '运行中',
  completed: '已完成',
  skipped: '已跳过',
  degraded: '降级',
}

function stateLabel(run: TaskRun): string {
  const key = run.state ?? run.verdict ?? ''
  return STATE_LABELS[key] ?? (key || '未知')
}

/** 源 ISO 串的墙钟形态（不因浏览器时区改写触发时刻）。 */
function formatTs(value?: string | null): string {
  if (!value) return '—'
  const matched = value.match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})/)
  return matched
    ? `${matched[1]}-${matched[2]}-${matched[3]} ${matched[4]}:${matched[5]}:${matched[6]}`
    : value
}

function budgetLabel(run: TaskRun): string {
  const used = run.rounds_used ?? 0
  return run.max_rounds == null ? `${used}/—` : `${used}/${run.max_rounds}`
}

async function reload(): Promise<void> {
  const epoch = connectionEpoch.value
  loading.value = true
  error.value = ''
  try {
    const body = await apiRequest<TasksBody>('GET', 'monitor/tasks')
    if (epoch !== connectionEpoch.value) return // 旧档案迟到运行记录作废
    runs.value = Array.isArray(body?.runs) ? body.runs : []
    total.value = typeof body?.total === 'number' ? body.total : runs.value.length
  } catch (e) {
    if (epoch !== connectionEpoch.value) return
    runs.value = []
    total.value = 0
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (epoch === connectionEpoch.value) loading.value = false
  }
}

onMounted(() => {
  void reload()
})

// 切换连接档案 → 旧运行记录清零并按新档案重新读取。
watch(connectionEpoch, () => {
  runs.value = []
  total.value = 0
  error.value = ''
  void reload()
})

defineExpose({ reload })
</script>

<template>
  <div>
    <div class="page-header">
      <div class="page-title">观测看板</div>
      <div class="page-desc">请求指标 · 工具稳定性与成本 — 基于 tool_calls 表（duration/success/caller）</div>
    </div>

    <!-- 定时任务最近运行（真实读面 /monitor/tasks） -->
    <div class="px-6 mt-4" data-testid="tasks-section">
      <div class="text-xs text-slate-500 mb-2">定时任务最近运行</div>
      <ErrorBanner :message="error" />
      <div v-if="loading" class="loading-skeleton" data-testid="tasks-loading" aria-hidden="true">
        <div class="loading-skeleton-line"></div>
        <div class="loading-skeleton-line"></div>
      </div>
      <template v-else-if="runs.length">
        <div
          class="session-row header"
          style="grid-template-columns: 150px 1.2fr 80px 70px 110px 1.3fr 80px"
        >
          <div>触发时间</div>
          <div>意图</div>
          <div>状态</div>
          <div>轮次/预算</div>
          <div>模型</div>
          <div>结果引用</div>
          <div>耗时</div>
        </div>
        <div
          v-for="(run, index) in runs"
          :key="`${run.intention_ref ?? 'run'}-${run.ts}-${index}`"
          class="session-row"
          data-testid="task-run-row"
          style="grid-template-columns: 150px 1.2fr 80px 70px 110px 1.3fr 80px"
        >
          <div data-testid="task-run-time">{{ formatTs(run.triggered_at || run.ts) }}</div>
          <div>{{ run.intention_ref || '—' }}</div>
          <div data-testid="task-run-state">
            {{ stateLabel(run) }}
            <div v-if="run.reason" class="text-xs text-slate-500">理由：{{ run.reason }}</div>
          </div>
          <div>{{ budgetLabel(run) }}</div>
          <div>{{ run.model || '—' }}</div>
          <div data-testid="task-run-result">{{ run.result_ref || '—' }}</div>
          <div>{{ run.duration_ms == null ? '—' : `${run.duration_ms}ms` }}</div>
        </div>
        <div class="text-xs text-slate-500 mt-2">共 {{ total }} 次裁决（最近优先）</div>
      </template>
      <div v-else class="empty-state" data-testid="tasks-empty">
        暂无定时任务运行记录——任务到点执行后，这里会显示触发时间、状态、模型/预算与结果引用。
      </div>
    </div>

    <!-- 概览卡片（占位） -->
    <div class="data-health-grid">
      <div class="health-card">
        <div class="label">HTTP 请求</div>
        <div class="placeholder-hint">请求指标待后端 /observability/* 端点点亮</div>
      </div>
      <div class="health-card">
        <div class="label">平均耗时</div>
        <div class="placeholder-hint">耗时指标待后端 /observability/* 端点点亮</div>
      </div>
      <div class="health-card">
        <div class="label">近期错误</div>
        <div class="placeholder-hint">错误计数待后端 /observability/* 端点点亮</div>
      </div>
      <div class="health-card">
        <div class="label">工具调用</div>
        <div class="placeholder-hint">调用统计待后端 /tool_stats 端点点亮</div>
      </div>
    </div>

    <!-- 工具稳定性表（表头结构保留，数据占位） -->
    <div class="px-6 mt-4">
      <div class="text-xs text-slate-500 mb-2">工具稳定性（按调用次数排序）</div>
      <div class="session-row header" style="grid-template-columns: 2fr 70px 80px 90px 90px 1.6fr 1.2fr">
        <div>工具</div>
        <div>调用</div>
        <div>成功率</div>
        <div>平均耗时</div>
        <div>最大耗时</div>
        <div>caller 分布</div>
        <div>稳定性</div>
      </div>
      <div class="placeholder-hint">工具统计待后端 /tool_stats 端点点亮</div>
    </div>

    <!-- 最近请求（占位） -->
    <div class="px-6 mt-4 mb-6">
      <div class="text-xs text-slate-500 mb-2">最近请求</div>
      <div class="session-row header" style="grid-template-columns: 150px 60px 2.6fr 70px 90px">
        <div>时间</div>
        <div>方法</div>
        <div>路径</div>
        <div>状态</div>
        <div>耗时</div>
      </div>
      <div class="placeholder-hint">请求记录待后端 /observability/metrics 端点点亮（指标随请求产生，重启后清空）</div>
    </div>

    <!-- 三态容器统一——空态温情化收编（占位话术口径不动，只换皮肤） -->
    <div class="px-6 mb-6">
      <div class="empty-state">
        观测台夜色安静——请求发生之后，指标会在这里一盏盏亮起。
      </div>
    </div>
  </div>
</template>
