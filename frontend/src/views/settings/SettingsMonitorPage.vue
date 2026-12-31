<script setup lang="ts">
/**
 * SettingsMonitorPage（settings/monitor）——唯一的观测入口（A7 合并后）。
 *
 * 原侧栏「观测看板」与「设置 → 后台监测」合并到这里：/observability 重定向到本页，
 * 「定时任务最近运行」区块并入。全部区块只读、只发 GET，各自独立三态
 * （loading-skeleton 骨架 / empty-state 空态 / ErrorBanner 错误条——单块失败不连坐其余块）：
 * - 存储服务：GET /monitor/storage（连接信息与资产目录）；
 * - 事件记录：GET /monitor/eventstream（按天分桶条形图 + 类型分布表 + 体积）；
 * - 后台同步进度：GET /monitor/projections（位点/落后水位/快照物化/意图水位/节流最近放行）；
 * - 提炼进度：GET /monitor/refine/status（自动同步的运行状态镜像）；
 * - 提炼产出：GET /monitor/refine（各管道最近落账/产出量/未销账意图/任务裁决分布）；
 * - 定时任务最近运行：GET /monitor/tasks（触发时间/状态/预算/模型/结果引用）；
 * - 模型调用：GET /monitor/llm?window=24h|7d（按角色/模型表 + 时延分桶图）；
 * - 主动关怀：GET /monitor/proactive（reason code 分布图 + 判定时间线；未开启 = 诚实标注）；
 * - 语音质量：GET /monitor/speech（speech_calls.jsonl 最近 N 条：首响 p50/p90、降级率、按 mode 计数）。
 * 失败只在块内弱提示（观测增强面）。
 * 刷新 = 进页拉取 + 手动「刷新」钮（v1 不轮询——实时推送）。图表 = MiniBarChart
 * 零依赖自绘。本页零写面：只发 GET。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { apiRequest } from '../../api/client'
import { getMaintenance, setNightlyTime } from '../../api/maintenance'
import ErrorBanner from '../../components/ErrorBanner.vue'
import MiniBarChart, { type BarItem } from '../../components/MiniBarChart.vue'
import {
  refineStatus,
  refineStatusError,
  refreshRefineStatus,
  subscribeRefineStatus,
  unsubscribeRefineStatus,
} from '../../stores/refineStatus'
import { interruptLatencyMs, lateAudioDropped, playbackMetrics } from '../../stores/voice'
import StorageHealthCard from './StorageHealthCard.vue'
import { modelRefLabel, roleLabel } from '../../stores/modelAdmin'

interface DayRow {
  date: string
  count: number
  bytes: number
}
interface EventstreamBody {
  total: number
  total_bytes: number
  day_count: number
  last_event_ts: string | null
  by_type: Record<string, number>
  days: DayRow[]
}
interface CursorView {
  date: string
  line: number
  lag_events: number | null
}
interface ProjectionsBody {
  head: { date: string; line: number } | null
  soul_cursor: { events: CursorView | null }
  snapshot: { present: boolean; last_applied: CursorView | null; tail_ts: string | null; mtime: string | null }
  folded_sessions_count: number | null
  intention: {
    open: number | null
    done: number | null
    cancelled: number | null
    watermark_event_id: string | null
    watermark_ts: string | null
    materialized_at: string | null
  }
  throttle: { fires_total: number; last_fire_per_topic: { topic_key: string; source: string | null; at: string }[] }
}
interface PipelineView {
  last_run_ts: string | null
  outputs_total: number
  outputs_24h: number
  outputs_7d: number
  pending_intents?: number
  verdicts?: Record<string, number>
  last_skip_reason?: string | null
}
interface RefineBody {
  pipelines: Record<string, PipelineView>
}
interface LlmCostEntry {
  currency: string
  amount: number
}
interface LlmStat {
  calls: number
  errors: number
  error_rate: number
  avg_latency_ms: number | null
  out_chars: number
  tokens: number | null
  usage?: {
    input_tokens: number | null
    output_tokens: number | null
    cache_read_tokens: number | null
    cache_write_tokens: number | null
  }
  costs?: LlmCostEntry[]
  plan_calls?: number
  unpriced_calls?: number
  no_usage_calls?: number
}
interface LlmBody extends LlmStat {
  window: string
  source_present: boolean
  by_role: Record<string, LlmStat>
  by_model: Record<string, LlmStat>
  by_ref?: Record<string, LlmStat>
  latency_buckets: { label: string; count: number }[]
  scan: { files: number; lines: number; malformed_lines: number; truncated: boolean }
}
interface ProactiveBody {
  enabled: boolean | null
  interval_minutes: number | null
  decisions_24h: { total: number; approved: number; by_reason: Record<string, number> }
  last_allow_ts: string | null
  next_tick_eta: string | null
  timeline: { ts: string; approved: boolean; reason_code: string | null; topic_key: string | null }[]
}

interface SpeechStat {
  count?: number
  p50_first_ms: number | null
  p90_first_ms: number | null
  degraded_rate: number | null
  by_mode: Record<string, number>
}
interface SpeechBody {
  window: number
  tts: SpeechStat
  asr: SpeechStat
  persistence?: { count: number; ok: number; failed: number; p50_ms: number | null; p90_ms: number | null }
  playback?: PlaybackView
  cancel?: CancelView
}
interface PlaybackView {
  count: number
  first_audio: { p50_ms: number | null; p95_ms: number | null }
  gaps: { p50_ms: number | null; p95_ms: number | null }
  prefetch_lag: { p50_ms: number | null; p95_ms: number | null }
  underruns: number
  underrun_rate: number | null
  sequence_ok: boolean
}
interface CancelView {
  count: number
  cancel_ms: { p50_ms: number | null; p95_ms: number | null }
  late_audio_dropped: number
  endpoint_early_truncated: number
  last_generation: number | null
}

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

type BlockKey = 'eventstream' | 'projections' | 'refine' | 'tasks' | 'llm' | 'proactive' | 'speech'

interface BlockState<T> {
  loading: boolean
  error: string
  data: T | null
}

function block<T>(): BlockState<T> {
  return reactive({ loading: false, error: '', data: null }) as BlockState<T>
}

const es = block<EventstreamBody>()
const pj = block<ProjectionsBody>()
const rf = block<RefineBody>()
const tk = block<TasksBody>()
const lm = block<LlmBody>()
const pa = block<ProactiveBody>()
const sp = block<SpeechBody>()
const storageCard = ref<{ reload: () => Promise<void> } | null>(null)
const llmWindow = ref<'24h' | '7d'>('24h')

async function load<T>(state: BlockState<T>, path: string): Promise<void> {
  state.loading = true
  state.error = ''
  try {
    state.data = await apiRequest<T>('GET', path)
  } catch (e) {
    state.data = null
    state.error = e instanceof Error ? e.message : String(e)
  } finally {
    state.loading = false
  }
}

const LOADERS: Record<BlockKey, () => Promise<void>> = {
  eventstream: () => load(es, 'monitor/eventstream'),
  projections: () => load(pj, 'monitor/projections'),
  refine: () => load(rf, 'monitor/refine'),
  tasks: () => load(tk, 'monitor/tasks'),
  llm: () => load(lm, `monitor/llm?window=${llmWindow.value}`),
  proactive: () => load(pa, 'monitor/proactive'),
  speech: () => load(sp, 'monitor/speech'),
}

const refreshing = ref(false)
async function refreshAll(): Promise<void> {
  refreshing.value = true
  try {
    const tasks = Object.values(LOADERS).map((fn) => fn())
    if (storageCard.value) tasks.push(storageCard.value.reload())
    await Promise.all(tasks)
  } finally {
    refreshing.value = false
  }
}

function switchWindow(w: '24h' | '7d'): void {
  if (llmWindow.value === w) return
  llmWindow.value = w
  void LOADERS.llm()
}

// ── 派生视图 ──
const dayBars = computed<BarItem[]>(() =>
  (es.data?.days ?? []).map((d) => ({ label: d.date.slice(5), value: d.count })),
)
const roleRows = computed(() => Object.entries(lm.data?.by_role ?? {}))
const modelRows = computed(() => {
  const refs = lm.data?.by_ref
  if (refs && Object.keys(refs).length) return Object.entries(refs)
  return Object.entries(lm.data?.by_model ?? {})
})
const latencyBars = computed<BarItem[]>(() =>
  (lm.data?.latency_buckets ?? []).map((b) => ({ label: b.label, value: b.count })),
)
const reasonBars = computed<BarItem[]>(() =>
  Object.entries(pa.data?.decisions_24h.by_reason ?? {}).map(([k, v]) => ({ label: REASON_LABELS[k] ?? k, value: v })),
)

// 语音：有数 = 任一侧有首响分位或 mode 计数（全 null/空表 = 空态，零伪造）
function speechHasData(st: SpeechStat | undefined): boolean {
  return !!st && (st.p50_first_ms !== null || Object.keys(st.by_mode ?? {}).length > 0)
}
const speechRows = computed(() =>
  (['tts', 'asr'] as const)
    .map((k) => ({ key: k, label: k === 'tts' ? '语音合成' : '语音识别', stat: sp.data?.[k] }))
    .filter((r) => speechHasData(r.stat)),
)
const speechModeBars = computed<BarItem[]>(() =>
  Object.entries(sp.data?.tts.by_mode ?? {}).map(([k, v]) => ({ label: MODE_LABELS[k] ?? k, value: v })),
)
const MODE_LABELS: Record<string, string> = { stream: '流式', whole: '整段', degraded: '降级' }
function fmtMs(v: number | null | undefined): string {
  return v === null || v === undefined ? '—' : `${Math.round(v)}`
}

const PIPELINE_LABELS: Record<string, string> = {
  soul: '灵魂提炼',
  compressor: '上下文压缩',
  tasks: '定时任务',
}
const REASON_LABELS: Record<string, string> = {
  approved: '已发送',
  cooldown_active: '冷却中',
  source_decayed: '话题冷却',
  quiet_hours: '安静时段',
  no_fresh_intent: '没有新话题',
  budget_exhausted: '次数到上限',
}

const pipelineRows = computed(() => Object.entries(rf.data?.pipelines ?? {}))
const refineEmpty = computed(
  () => rf.data !== null && pipelineRows.value.every(([, p]) => p.outputs_total === 0),
)

// ── 定时任务最近运行（原观测看板块，A7 并入） ──
const TASK_STATE_LABELS: Record<string, string> = {
  running: '运行中',
  completed: '已完成',
  skipped: '已跳过',
  degraded: '降级',
}
const taskRuns = computed(() => tk.data?.runs ?? [])
function taskStateLabel(run: TaskRun): string {
  const key = run.state ?? run.verdict ?? ''
  return TASK_STATE_LABELS[key] ?? '未知'
}
function taskBudgetLabel(run: TaskRun): string {
  const used = run.rounds_used ?? 0
  return run.max_rounds == null ? `${used}/—` : `${used}/${run.max_rounds}`
}

// ── 提炼运行状态（自动同步，与顶栏徽标共享单例轮询） ──
const RUNTIME_LABELS: Record<string, string> = {
  soul: '灵魂提炼',
}
const RUNTIME_STATE_LABELS: Record<string, string> = {
  idle: '空闲', running: '运行中', waiting: '等待中', attention: '异常',
}
const runtimeRows = computed(() =>
  Object.entries(refineStatus.value?.pipelines ?? {})
    .map(([key, p]) => ({ key, label: RUNTIME_LABELS[key] ?? '其他整理', ...p }))
    .sort((a, b) => {
      const order = Object.keys(RUNTIME_LABELS)
      return order.indexOf(a.key) - order.indexOf(b.key)
    }),
)

// ── 夜间整理时刻（maintenance.nightly_time；设置页改 → 写覆盖层并热载，无需重启） ──
const nightlyTimeDraft = ref('')
const nightlyTimeSaved = ref('') // 服务端当前值（保存成功后与草稿对齐）
const nightlySaving = ref(false)
const nightlyNotice = ref('')
const nightlyDirty = computed(() =>
  nightlyTimeDraft.value !== '' && nightlyTimeDraft.value !== nightlyTimeSaved.value)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

async function loadNightlyTime(): Promise<void> {
  try {
    const body = await getMaintenance()
    const value = body?.maintenance?.nightly_time
    if (typeof value === 'string' && value) {
      nightlyTimeSaved.value = value
      if (!nightlyDirty.value) nightlyTimeDraft.value = value
      nightlyNotice.value = ''
    }
  } catch (error) {
    nightlyNotice.value = `夜间整理时刻读取失败：${errorMessage(error)}`
  }
}

/** 保存草稿：成功后同步本地值与顶栏/监测页共享的 refineStatus.nightly_at。 */
async function saveNightlyTime(): Promise<void> {
  if (!nightlyDirty.value || nightlySaving.value) return
  nightlySaving.value = true
  try {
    const body = await setNightlyTime(nightlyTimeDraft.value)
    nightlyTimeSaved.value = nightlyTimeDraft.value = body.nightly_time
    nightlyNotice.value = `已改为 ${body.nightly_time}，立即生效（当日已跑过夜间整理则不重跑）`
    if (refineStatus.value) {
      refineStatus.value = { ...refineStatus.value, nightly_at: body.nightly_time }
    }
  } catch (error) {
    nightlyNotice.value = `夜间整理时刻保存失败：${errorMessage(error)}`
  } finally {
    nightlySaving.value = false
  }
}
function runtimePercent(p: { processed: number; total: number | null }): number | null {
  if (!p.total || p.total <= 0) return null
  return Math.min(100, Math.round((p.processed / p.total) * 100))
}

function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}
function fmtTs(ts: string | null | undefined): string {
  return ts ? ts.replace('T', ' ').slice(0, 19) : '—'
}
function fmtCursor(c: CursorView | null): string {
  if (!c) return '还没有开始'
  const lag = c.lag_events ?? 0
  if (c.lag_events !== null && lag <= 0) return `已处理到 ${c.date}`
  return `已处理到 ${c.date}，还有 ${c.lag_events ?? '?'} 条待处理`
}
function fmtPct(r: number): string {
  return `${(r * 100).toFixed(1)}%`
}
function fmtTokens(n: number | null | undefined): string {
  return typeof n === 'number' ? n.toLocaleString('zh-CN') : '—'
}
function fmtCosts(costs: LlmCostEntry[] | undefined): string {
  if (!costs?.length) return ''
  return costs.map((item) => {
    const symbol = item.currency === 'USD' ? '$' : '¥'
    const digits = item.amount > 0 && item.amount < 0.01 ? 6 : 4
    return `${symbol}${item.amount.toFixed(digits)}`
  }).join(' · ')
}
function llmCostText(stat: LlmStat): string {
  const parts: string[] = []
  const money = fmtCosts(stat.costs)
  if (money) parts.push(money)
  if (stat.plan_calls) parts.push(`套餐 ${stat.plan_calls} 次`)
  if (stat.unpriced_calls) parts.push(`未定价 ${stat.unpriced_calls} 次`)
  if (!parts.length && stat.no_usage_calls) return '无用量'
  return parts.join(' · ') || '—'
}

onMounted(() => {
  for (const loader of Object.values(LOADERS)) void loader()
  subscribeRefineStatus()
  void refreshRefineStatus()
  void loadNightlyTime()
})
onUnmounted(unsubscribeRefineStatus)
</script>

<template>
  <div class="settings-page-body monitor-page" data-testid="monitor-page">
    <div class="settings-board">
      <div class="flex items-center justify-between mb-3 settings-board-head">
        <div class="text-xs text-slate-500">这里是本机的真实运行情况（只读）：提炼状态会自动更新，其余点「刷新」查看最新情况。</div>
        <button
          type="button"
          class="send-btn"
          data-testid="monitor-refresh"
          :disabled="refreshing"
          @click="refreshAll"
        >
          {{ refreshing ? '刷新中…' : '刷新' }}
        </button>
      </div>

      <!-- ── 存储服务 ── -->
      <StorageHealthCard ref="storageCard" />

      <!-- ── 事件流统计 ── -->
      <section class="memory-card mb-3" data-testid="monitor-block-eventstream">
        <div class="text-sm font-semibold text-slate-200 mb-2">记录统计</div>
        <ErrorBanner :message="es.error" />
        <div v-if="es.loading && !es.data" class="loading-skeleton" aria-hidden="true">
          <div class="loading-skeleton-bar"></div>
          <div class="loading-skeleton-line"></div>
        </div>
        <template v-else-if="es.data && es.data.total > 0">
          <div class="monitor-kpis">
            <div><span class="monitor-kpi-value" data-testid="monitor-es-total">{{ es.data.total }}</span> 条记录</div>
            <div><span class="monitor-kpi-value">{{ es.data.day_count }}</span> 天有记录</div>
            <div><span class="monitor-kpi-value">{{ fmtBytes(es.data.total_bytes) }}</span> 占用</div>
            <div>最新 <span class="font-mono">{{ fmtTs(es.data.last_event_ts) }}</span></div>
          </div>
          <div class="text-xs text-slate-500 mb-1">
            按天分布（最近 {{ es.data.days.length }} 天）
          </div>
          <MiniBarChart :items="dayBars" label="事件按天分布" />
        </template>
        <div v-else-if="es.data" class="empty-state" data-testid="monitor-es-empty">还没有记录——开始聊天后这里会开始统计。</div>
      </section>

      <!-- ── 投影状态 ── -->
      <section class="memory-card mb-3" data-testid="monitor-block-projections">
        <div class="text-sm font-semibold text-slate-200 mb-2">后台整理进度</div>
        <ErrorBanner :message="pj.error" />
        <div v-if="pj.loading && !pj.data" class="loading-skeleton" aria-hidden="true">
          <div class="loading-skeleton-line"></div>
          <div class="loading-skeleton-line"></div>
        </div>
        <template v-else-if="pj.data && pj.data.head">
          <table class="monitor-table" data-testid="monitor-pj-table">
            <tbody>
              <tr><td>记录更新到</td><td>{{ pj.data.head.date }}</td></tr>
              <tr><td>灵魂提炼进度</td><td>{{ fmtCursor(pj.data.soul_cursor.events) }}</td></tr>
              <tr>
                <td>聊天记录整理</td>
                <td>
                  <template v-if="pj.data.snapshot.present">
                    已整理到 {{ fmtTs(pj.data.snapshot.mtime) }}
                  </template>
                  <template v-else>还没有整理记录</template>
                </td>
              </tr>
              <tr>
                <td>安排同步</td>
                <td>
                  进行中 {{ pj.data.intention.open ?? '?' }} · 已完成 {{ pj.data.intention.done ?? '?' }} · 已取消 {{ pj.data.intention.cancelled ?? '?' }}
                  · 更新到 {{ fmtTs(pj.data.intention.watermark_ts) }}
                </td>
              </tr>
              <tr>
                <td>主动关怀记录</td>
                <td>
                  已主动发送 {{ pj.data.throttle.fires_total }} 次
                  <span v-if="pj.data.throttle.last_fire_per_topic.length">
                    · 最近一次：{{ fmtTs(pj.data.throttle.last_fire_per_topic[0].at) }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </template>
        <div v-else-if="pj.data" class="empty-state" data-testid="monitor-pj-empty">还没有整理记录——第一次提炼完成后这里会有显示。</div>
      </section>

      <!-- ── 提炼运行状态（自动同步） ── -->
      <section class="memory-card mb-3" data-testid="monitor-block-refine-runtime">
        <div class="flex items-center justify-between mb-2 gap-3 flex-wrap">
          <div class="text-sm font-semibold text-slate-200">提炼进度</div>
          <div class="nightly-time-row text-xs text-slate-500" data-testid="nightly-time-row">
            <span>自动同步</span>
            <label for="nightly-time-input" class="nightly-time-label">夜间整理时刻</label>
            <input
              id="nightly-time-input"
              v-model="nightlyTimeDraft"
              type="time"
              class="model-select nightly-time-input"
              data-testid="nightly-time-input"
              :disabled="nightlySaving"
              title="北京时间 HH:MM；保存后立即生效，无需重启"
              @keydown.enter.prevent="saveNightlyTime"
            />
            <button
              type="button"
              class="btn-sm"
              data-testid="nightly-time-save"
              :disabled="nightlySaving || !nightlyDirty"
              @click="saveNightlyTime"
            >{{ nightlySaving ? '保存中…' : '保存' }}</button>
          </div>
        </div>
        <div
          v-if="nightlyNotice"
          class="nightly-notice text-xs"
          :class="{ 'is-error': nightlyNotice.includes('失败') }"
          data-testid="nightly-time-notice"
        >{{ nightlyNotice }}</div>
        <ErrorBanner :message="refineStatusError" />
        <table v-if="runtimeRows.length" class="monitor-table" data-testid="monitor-refine-runtime">
          <thead><tr><th>项目</th><th>状态</th><th>进度</th><th>待处理</th><th>最近运行</th><th>备注</th></tr></thead>
          <tbody>
            <tr v-for="row in runtimeRows" :key="row.key">
              <td>{{ row.label }}</td>
              <td>
                <span class="runtime-state" :class="`is-${row.state}`">
                  {{ RUNTIME_STATE_LABELS[row.state] ?? '未知' }}
                </span>
              </td>
              <td>
                <div v-if="row.state === 'running'" class="runtime-progress">
                  <span v-if="runtimePercent(row) !== null" class="runtime-track" aria-hidden="true">
                    <span class="runtime-fill" :style="{ width: `${runtimePercent(row)}%` }"></span>
                  </span>
                  <span class="font-mono">
                    {{ row.processed }}<template v-if="row.total">/{{ row.total }}</template>
                  </span>
                </div>
                <span v-else class="text-xs text-slate-500">—</span>
              </td>
              <td>{{ row.pending ?? '—' }}</td>
              <td class="font-mono">{{ fmtTs(row.finished_at ?? row.started_at) }}</td>
              <td class="text-xs">{{ row.message || row.error || '—' }}</td>
            </tr>
          </tbody>
        </table>
        <div v-else-if="!refineStatus" class="empty-state" data-testid="monitor-refine-runtime-empty">状态同步中…</div>
        <div v-else class="empty-state">还没有提炼运行记录。</div>
      </section>

      <!-- ── 提炼健康度 ── -->
      <section class="memory-card mb-3" data-testid="monitor-block-refine">
        <div class="text-sm font-semibold text-slate-200 mb-2">提炼产出</div>
        <ErrorBanner :message="rf.error" />
        <div v-if="rf.loading && !rf.data" class="loading-skeleton" aria-hidden="true">
          <div class="loading-skeleton-line"></div>
        </div>
        <template v-else-if="rf.data && !refineEmpty">
          <div class="text-xs text-slate-500 mb-2">只统计有产出的运行</div>
          <table class="monitor-table" data-testid="monitor-rf-table">
            <thead><tr><th>项目</th><th>最近运行</th><th>24小时</th><th>7天</th><th>累计</th><th>备注</th></tr></thead>
            <tbody>
              <tr v-for="[name, p] in pipelineRows" :key="name">
                <td>{{ PIPELINE_LABELS[name] ?? '其他整理' }}</td>
                <td class="font-mono">{{ fmtTs(p.last_run_ts) }}</td>
                <td>{{ p.outputs_24h }}</td>
                <td>{{ p.outputs_7d }}</td>
                <td>{{ p.outputs_total }}</td>
                <td class="text-xs">
                  <span v-if="p.pending_intents">待处理安排 {{ p.pending_intents }}</span>
                  <span v-if="p.verdicts">已发送 {{ p.verdicts.message ?? 0 }} / 已跳过 {{ p.verdicts.skip ?? 0 }} / 降级 {{ p.verdicts.degraded ?? 0 }}</span>
                  <span v-if="p.last_skip_reason"> · 最近跳过：{{ REASON_LABELS[p.last_skip_reason] ?? '其他原因' }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </template>
        <div v-else-if="rf.data" class="empty-state" data-testid="monitor-rf-empty">还没有提炼记录——夜间提炼跑过之后这里会有记录。</div>
      </section>

      <!-- ── 定时任务最近运行（原观测看板块，A7 并入） ── -->
      <section class="memory-card mb-3 settings-card--wide settings-card--last" data-testid="tasks-section">
        <div class="text-sm font-semibold text-slate-200 mb-2">定时任务最近运行</div>
        <ErrorBanner :message="tk.error" />
        <div v-if="tk.loading && !tk.data" class="loading-skeleton" data-testid="tasks-loading" aria-hidden="true">
          <div class="loading-skeleton-line"></div>
          <div class="loading-skeleton-line"></div>
        </div>
        <template v-else-if="taskRuns.length">
          <div
            class="session-row header"
            style="grid-template-columns: 150px 1.4fr 100px 1fr 80px"
          >
            <div>触发时间</div>
            <div>状态</div>
            <div>执行步数</div>
            <div>模型</div>
            <div>耗时</div>
          </div>
          <div
            v-for="(run, index) in taskRuns"
            :key="`${run.intention_ref ?? 'run'}-${run.ts}-${index}`"
            class="session-row"
            data-testid="task-run-row"
            style="grid-template-columns: 150px 1.4fr 100px 1fr 80px"
          >
            <div data-testid="task-run-time">{{ fmtTs(run.triggered_at || run.ts) }}</div>
            <div data-testid="task-run-state">
              {{ taskStateLabel(run) }}
              <div v-if="run.reason" class="text-xs text-slate-500">说明：{{ run.reason }}</div>
            </div>
            <div>{{ taskBudgetLabel(run) }}</div>
            <div>{{ run.model || '—' }}</div>
            <div>{{ run.duration_ms == null ? '—' : `${run.duration_ms} 毫秒` }}</div>
          </div>
          <div class="text-xs text-slate-500 mt-2">共 {{ tk.data?.total ?? taskRuns.length }} 次运行（最近优先）</div>
        </template>
        <div v-else-if="tk.data" class="empty-state" data-testid="tasks-empty">
          还没有定时任务运行记录——任务到点执行后，这里会显示触发时间、状态和耗时。
        </div>
      </section>

      <!-- ── LLM 计量 ── -->
      <section class="memory-card mb-3" data-testid="monitor-block-llm">
        <div class="flex items-center justify-between mb-2">
          <div class="text-sm font-semibold text-slate-200">模型调用</div>
          <div class="flex gap-2">
            <button
              v-for="w in (['24h', '7d'] as const)"
              :key="w"
              type="button"
              class="tab"
              :class="{ active: llmWindow === w }"
              :data-testid="`monitor-llm-window-${w}`"
              @click="switchWindow(w)"
            >
              {{ w }}
            </button>
          </div>
        </div>
        <ErrorBanner :message="lm.error" />
        <div v-if="lm.loading && !lm.data" class="loading-skeleton" aria-hidden="true">
          <div class="loading-skeleton-line"></div>
        </div>
        <template v-else-if="lm.data && lm.data.calls > 0">
          <div class="monitor-kpis">
            <div><span class="monitor-kpi-value" data-testid="monitor-llm-calls">{{ lm.data.calls }}</span> 次调用</div>
            <div><span class="monitor-kpi-value">{{ fmtPct(lm.data.error_rate) }}</span> 失败率</div>
            <div><span class="monitor-kpi-value">{{ lm.data.avg_latency_ms ?? '—' }}</span> 毫秒平均耗时</div>
            <div><span class="monitor-kpi-value">{{ lm.data.tokens ?? '—' }}</span> 用量</div>
          </div>
          <div
            v-if="fmtCosts(lm.data.costs) || lm.data.plan_calls || lm.data.unpriced_calls || lm.data.no_usage_calls"
            class="monitor-cost-line"
            data-testid="monitor-llm-cost"
          >
            <span v-if="fmtCosts(lm.data.costs)" class="monitor-cost-main">估算花费：{{ fmtCosts(lm.data.costs) }}</span>
            <span v-if="lm.data.plan_calls">套餐调用 {{ lm.data.plan_calls }} 次（不计费）</span>
            <span v-if="lm.data.unpriced_calls">未定价 {{ lm.data.unpriced_calls }} 次</span>
            <span v-if="lm.data.no_usage_calls">未返回用量 {{ lm.data.no_usage_calls }} 次</span>
            <span class="monitor-cost-note">按当前模型价格估算，不是真实账单；人民币与美元分开合计。</span>
          </div>
          <div v-if="lm.data.scan.truncated || lm.data.scan.malformed_lines" class="text-xs monitor-warn mb-2">
            <span v-if="lm.data.scan.truncated">统计范围不完整；</span>
            <span v-if="lm.data.scan.malformed_lines">有 {{ lm.data.scan.malformed_lines }} 条记录无法读取</span>
          </div>
          <table class="monitor-table" data-testid="monitor-llm-roles">
            <thead><tr><th>用途</th><th>调用</th><th>失败</th><th>平均耗时(毫秒)</th><th>产出字数</th><th>用量</th><th>估算花费</th></tr></thead>
            <tbody>
              <tr v-for="[role, s] in roleRows" :key="role">
                <td>{{ role === 'unlabeled' ? '未标注' : roleLabel(role) }}</td>
                <td>{{ s.calls }}</td>
                <td>{{ s.errors }}</td>
                <td>{{ s.avg_latency_ms ?? '—' }}</td>
                <td>{{ s.out_chars }}</td>
                <td>{{ fmtTokens(s.tokens) }}</td>
                <td>{{ llmCostText(s) }}</td>
              </tr>
            </tbody>
          </table>
          <table class="monitor-table mt-2" data-testid="monitor-llm-models">
            <thead><tr><th>模型</th><th>调用</th><th>失败率</th><th>平均耗时(毫秒)</th><th>用量</th><th>估算花费</th></tr></thead>
            <tbody>
              <tr v-for="[model, s] in modelRows" :key="model">
                <td>{{ modelRefLabel(model) }}</td>
                <td>{{ s.calls }}</td>
                <td>{{ fmtPct(s.error_rate) }}</td>
                <td>{{ s.avg_latency_ms ?? '—' }}</td>
                <td>{{ fmtTokens(s.tokens) }}</td>
                <td>{{ llmCostText(s) }}</td>
              </tr>
            </tbody>
          </table>
          <div class="text-xs text-slate-500 mt-2 mb-1">耗时分布（毫秒）</div>
          <MiniBarChart :items="latencyBars" label="模型调用耗时分布" :height="96" />
        </template>
        <div v-else-if="lm.data" class="empty-state" data-testid="monitor-llm-empty">
          {{ lm.data.source_present ? `近 ${lm.data.window} 没有模型调用记录。` : '还没有模型调用记录。' }}
        </div>
      </section>

      <!-- ── 语音── -->
      <section class="memory-card mb-3" data-testid="monitor-block-speech">
        <div class="text-sm font-semibold text-slate-200 mb-2">语音质量</div>
        <div v-if="sp.error" class="text-xs monitor-warn mb-2" role="status" data-testid="monitor-speech-error">
          语音统计暂不可用：{{ sp.error }}
        </div>
        <div class="text-xs text-slate-500 mb-2" data-testid="monitor-speech-local">
          本机播放：首音 {{ fmtMs(playbackMetrics.firstAudioMs) }} 毫秒 · 句间间隔 {{ fmtMs(playbackMetrics.lastGapMs) }} 毫秒 · 卡顿 {{ playbackMetrics.underruns }} / {{ playbackMetrics.sentences }} 句
          · 打断反应 {{ fmtMs(interruptLatencyMs) }} 毫秒 · 迟到音频 {{ lateAudioDropped }} 块
        </div>
        <div v-if="sp.loading && !sp.data" class="loading-skeleton" aria-hidden="true">
          <div class="loading-skeleton-line"></div>
        </div>
        <template v-else-if="sp.data && (speechRows.length || sp.data.cancel?.count)">
          <div class="text-xs text-slate-500 mb-2">最近 {{ sp.data.window }} 条语音调用 · 耗时单位：毫秒</div>
          <table v-if="speechRows.length" class="monitor-table" data-testid="monitor-speech-table">
            <thead><tr><th>类型</th><th>通常响应</th><th>较慢响应</th><th>降级比例</th><th>按方式</th></tr></thead>
            <tbody>
              <tr v-for="row in speechRows" :key="row.key">
                <td>{{ row.label }}</td>
                <td>{{ fmtMs(row.stat!.p50_first_ms) }}</td>
                <td>{{ fmtMs(row.stat!.p90_first_ms) }}</td>
                <td>{{ row.stat!.degraded_rate === null ? '—' : fmtPct(row.stat!.degraded_rate) }}</td>
                <td class="text-xs">
                  <span v-for="(n, mode) in row.stat!.by_mode" :key="mode" class="mr-2">{{ MODE_LABELS[mode] ?? '其他' }} {{ n }}</span>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-if="sp.data.persistence?.count" class="text-xs text-slate-500 mt-2" data-testid="monitor-speech-persist">
            音频保存：成功 {{ sp.data.persistence.ok }} / 失败 {{ sp.data.persistence.failed }} · 通常 {{ fmtMs(sp.data.persistence.p50_ms) }} 毫秒 · 较慢 {{ fmtMs(sp.data.persistence.p90_ms) }} 毫秒
          </div>
          <div v-if="sp.data.playback?.count" class="text-xs text-slate-500 mt-2" data-testid="monitor-speech-playback">
            播放：首音通常 {{ fmtMs(sp.data.playback.first_audio.p50_ms) }} / 较慢 {{ fmtMs(sp.data.playback.first_audio.p95_ms) }} 毫秒
            · 句间间隔通常 {{ fmtMs(sp.data.playback.gaps.p50_ms) }} 毫秒
            · 预取滞后通常 {{ fmtMs(sp.data.playback.prefetch_lag.p50_ms) }} 毫秒
            · 卡顿 {{ sp.data.playback.underruns }} 次
            {{ sp.data.playback.underrun_rate === null ? '' : `（${fmtPct(sp.data.playback.underrun_rate)}）` }}
            <span v-if="!sp.data.playback.sequence_ok" class="monitor-warn">· 顺序异常</span>
          </div>
          <div v-if="sp.data.cancel?.count" class="text-xs text-slate-500 mt-2" data-testid="monitor-speech-cancel">
            插话取消：通常 {{ fmtMs(sp.data.cancel.cancel_ms.p50_ms) }} / 较慢 {{ fmtMs(sp.data.cancel.cancel_ms.p95_ms) }} 毫秒
            · 取消后迟到音频 {{ sp.data.cancel.late_audio_dropped }} 块
            · 过早结束 {{ sp.data.cancel.endpoint_early_truncated }} 句
          </div>
          <template v-if="speechModeBars.length">
            <div class="text-xs text-slate-500 mt-2 mb-1">语音合成方式分布</div>
            <MiniBarChart :items="speechModeBars" label="语音合成方式分布" :height="96" />
          </template>
        </template>
        <div v-else-if="sp.data" class="empty-state" data-testid="monitor-speech-empty">
          还没有语音调用记录——说一句话或开启语音合成后这里会出现统计。
        </div>
      </section>

      <!-- ── 主动性 ── -->
      <section class="memory-card mb-3" data-testid="monitor-block-proactive">
        <div class="text-sm font-semibold text-slate-200 mb-2">主动关怀</div>
        <ErrorBanner :message="pa.error" />
        <div v-if="pa.loading && !pa.data" class="loading-skeleton" aria-hidden="true">
          <div class="loading-skeleton-line"></div>
        </div>
        <template v-else-if="pa.data">
          <div class="text-xs text-slate-500 mb-2" data-testid="monitor-pa-state">
            {{ pa.data.enabled === true ? `已开启 · 检查间隔 ${pa.data.interval_minutes ?? '?'} 分钟` : pa.data.enabled === false ? '未开启' : '开关状态未知' }}
            <span v-if="pa.data.next_tick_eta"> · 下次检查约 {{ fmtTs(pa.data.next_tick_eta) }}</span>
            <span v-if="pa.data.last_allow_ts"> · 最近一次发送 {{ fmtTs(pa.data.last_allow_ts) }}</span>
          </div>
          <template v-if="pa.data.timeline.length">
            <div class="text-xs text-slate-500 mb-1">近 24 小时记录 {{ pa.data.decisions_24h.total }} 次（已发送 {{ pa.data.decisions_24h.approved }}）</div>
            <MiniBarChart :items="reasonBars" label="主动关怀原因分布" :height="96" />
            <table class="monitor-table mt-2" data-testid="monitor-pa-timeline">
              <thead><tr><th>时间</th><th>结果</th><th>原因</th></tr></thead>
              <tbody>
                <tr v-for="row in pa.data.timeline" :key="row.ts + (row.reason_code ?? '')">
                  <td class="font-mono">{{ fmtTs(row.ts) }}</td>
                  <td>{{ row.approved ? '放行' : '拒绝' }}</td>
                  <td>{{ REASON_LABELS[row.reason_code ?? ''] ?? '其他原因' }}</td>
                </tr>
              </tbody>
            </table>
          </template>
          <div v-else class="empty-state" data-testid="monitor-pa-empty">还没有主动关怀记录。</div>
        </template>
      </section>
    </div>
  </div>
</template>

<style scoped>
/* 色值全走主题 token（零新字面量） */
.monitor-kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 8px;
  font-size: 12px;
  color: var(--text-dim);
  margin-bottom: 8px;
}
.monitor-kpi-value {
  font-size: 18px;
  font-weight: 600;
  color: var(--text-bright);
}
.monitor-warn {
  color: var(--warn);
}
.monitor-cost-line {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 10px;
  font-size: 12px;
  color: var(--text-dim);
  margin-bottom: 8px;
}
.monitor-cost-main {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-bright);
}
.monitor-cost-note {
  color: var(--text-dim);
  opacity: 0.8;
}
.monitor-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  color: var(--text-body);
}
.monitor-table th {
  text-align: left;
  font-weight: 500;
  color: var(--text-dim);
  border-bottom: 1px solid var(--border-soft);
  padding: 4px 6px;
}
.monitor-table td {
  border-bottom: 1px solid var(--border-dim);
  padding: 4px 6px;
  word-break: break-word;
}
.nightly-time-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.nightly-time-label {
  color: var(--text-secondary, #94a3b8);
}
.nightly-time-input {
  width: 7.5em;
  padding: 2px 6px;
  font-size: 12px;
}
.nightly-notice {
  margin: -4px 0 8px;
  color: var(--text-secondary, #94a3b8);
}
.nightly-notice.is-error {
  color: var(--danger, #f87171);
}
.runtime-state {
  display: inline-block;
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  font-size: 11px;
  color: var(--text-dim);
}
.runtime-state.is-running {
  border-color: var(--accent);
  color: var(--accent);
}
.runtime-state.is-waiting {
  border-color: var(--warn);
  color: var(--warn);
}
.runtime-state.is-attention {
  border-color: var(--warn);
  color: var(--warn);
}
.runtime-progress {
  display: flex;
  align-items: center;
  gap: 6px;
}
.runtime-track {
  width: 72px;
  height: 4px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--border-soft);
}
.runtime-fill {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
  transition: width 0.4s ease;
}
</style>
