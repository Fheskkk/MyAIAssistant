<script setup lang="ts">
/**
 * 向量模型状态卡（GET /knowledge/embeddings/spaces · POST .../probe · POST jobs/{id}/retry）。
 *
 * 向量（embedding）模型是配置托管项：只在 models.yaml / models.local.yaml 的
 * roles.embedding 维护，改绑 = 改配置文件 + 重启；启动对账发现默认空间身份与配置
 * 模型不符即清空旧向量并后台全量重嵌。本卡不选模型、不构建、不切换——只展示
 * 当前模型与空间状态、重建进度、暂停原因，并提供「检测」（解除暂停）与
 * 「重试」（失败作业）。按库绑定向量模型已下线，这里不再展示库绑定。
 *
 * 后端契约：GET spaces 每行可带 `error_code` / `error_label`、`pause`（对象或
 * 布尔）、`paused`、`last_probe_at` / `last_probe_ok`、作业 `job`（含 batch_size）。
 * 服务端字段缺席/旧服务端时按未知展示，不臆造状态。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { apiRequest, ApiError } from '../../api/client'
import ErrorBanner from '../../components/ErrorBanner.vue'
import { errorCodeLabel, formatHealthTime } from '../../stores/modelAdmin'

interface SpaceJob {
  job_id: string
  kind?: string | null
  status: string
  processed: number
  total: number
  batch_size?: number | null
  error?: string | null
  error_code?: string | null
  error_label?: string | null
}

interface SpacePause {
  code?: string | null
  reason?: string | null
  message?: string | null
  paused_at?: string | null
  at?: string | null
}

interface SpaceRow {
  space_id: string
  provider?: string
  model: string
  dimensions: number
  metric?: string
  status: string
  chunks?: number
  is_default?: boolean
  model_available?: boolean | null
  paused?: boolean
  pause?: SpacePause | boolean | string | null
  last_probe_at?: string | null
  last_probe_ok?: boolean | null
  job?: SpaceJob | null
}

interface ProbePayload {
  ok?: boolean | null
  success?: boolean | null
  status?: string | null
  dimensions?: number | null
  dim?: number | null
  elapsed_ms?: number | null
  duration_ms?: number | null
  error_code?: string | null
  error_label?: string | null
  reason?: string | null
  message?: string | null
  error?: string | null
}

interface SpacesPayload {
  default_space_id?: string | null
  active_space_id?: string | null
  spaces?: SpaceRow[]
  remote_egress?: { enabled?: boolean; notice?: string }
}

interface PauseInfo {
  paused: boolean
  code: string
  reason: string
}

interface ProbeResult {
  model: string
  ok: boolean
  dimensions: number | null
  elapsedMs: number | null
  reason: string
  detail: string
}

interface ErrorView {
  text: string
  detail: string
}

const DEFAULT_EGRESS_NOTICE =
  '重建时，知识片段正文会发送到配置文件里绑定的远程向量模型服务商；请确认文本外发符合你的隐私要求。'
const STATUS_LABELS: Record<string, string> = {
  building: '构建中',
  ready: '重建中',
  active: '当前使用',
  archived: '已归档',
  failed: '重建失败',
  paused: '已暂停',
}
/** 向量构建/检测常见错误码补充分类；通用码回落到渠道健康同一份标签。 */
const EMBED_ERROR_LABELS: Record<string, string> = {
  invalid_model: '这个渠道里没有可用的向量模型',
  embedder_unavailable: '向量模型不可用（配置未绑定、渠道未配置或缺少密钥）',
  space_identity_mismatch: '同名模型的向量维度与已有空间不一致',
  space_paused: '空间已暂停：模型服务连续出错',
  embedding_paused: '向量空间已暂停：请先点「检测」',
  job_running: '已有任务在运行，请等它完成',
  interrupted_by_restart: '服务重启，任务中断了，请重试',
  switch_failed: '向量重建失败，请重试',
  batch_too_large: '一次发送的资料太多，模型服务拒绝了请求',
  payload_too_large: '一次发送的资料太多，超过了模型服务的限制',
  embedding_timeout: '模型服务超时：这一批资料太久没有返回',
  auth_invalid: '密钥无效或没有调用权限',
  invalid_api_key: '密钥无效',
  quota_exceeded: '额度不足或已用完',
}
const CJK_RE = /[\u4e00-\u9fff]/

const loading = ref(false)
const failed = ref(false)
const unavailable = ref(false)
const error = ref('')
const actionError = ref<ErrorView | null>(null)
const busy = ref(false)
const probing = ref(false)
const probeResult = ref<ProbeResult | null>(null)
const payload = ref<SpacesPayload | null>(null)
const remoteNotice = ref(DEFAULT_EGRESS_NOTICE)
let pollTimer: ReturnType<typeof setTimeout> | null = null
let disposed = false

const spaces = computed<SpaceRow[]>(() => payload.value?.spaces ?? [])
const defaultSpaceId = computed<string>(() => (
  payload.value?.default_space_id ?? payload.value?.active_space_id ?? ''))
/** 当前空间：默认空间优先；重建中（对账已清场、尚未激活）= 唯一未归档的那个。 */
const current = computed<SpaceRow | null>(() => {
  const id = defaultSpaceId.value
  return spaces.value.find((space) => space.space_id === id)
    ?? spaces.value.find((space) => space.is_default === true)
    ?? spaces.value.find((space) => space.status === 'active')
    ?? spaces.value.find((space) => space.status !== 'archived')
    ?? null
})
const archivedCount = computed(() => (
  spaces.value.filter((space) => space.space_id !== current.value?.space_id).length))
const modelText = computed(() => {
  const space = current.value
  if (!space) return '未绑定'
  const provider = (space.provider ?? '').trim()
  return provider ? `${provider}/${space.model}` : space.model
})

function errText(value: unknown): string {
  return value instanceof Error ? value.message : String(value)
}
function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}
function numberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}
function isUnavailable(value: unknown): boolean {
  return !!value && typeof value === 'object' && (value as { status?: unknown }).status === 503
}
function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status
}
function progress(space: SpaceRow): number {
  const total = space.job?.total ?? 0
  if (!total) return 0
  return Math.round(((space.job?.processed ?? 0) / total) * 100)
}
function progressLabel(space: SpaceRow): string {
  const job = space.job
  if (!job || (job.status !== 'queued' && job.status !== 'running')) return ''
  if (job.status === 'queued') return '等待重建'
  if (!job.total) return '正在统计需要重新嵌入的知识片段…'
  return `${job.processed}/${job.total} · ${progress(space)}%`
}
function retryable(space: SpaceRow | null): boolean {
  return space?.job?.status === 'failed'
}
const running = computed(() => {
  const job = current.value?.job
  return !!job && (job.status === 'queued' || job.status === 'running')
})

/** 错误码 → 中文；未收录返回空串（调用方改用兜底文案，把码放详情）。 */
function embedErrorLabel(code: string): string {
  if (!code) return ''
  return EMBED_ERROR_LABELS[code] ?? errorCodeLabel(code)
}

/** 暂停态归一化：对象 / 布尔 / 字符串三种形态都读得懂。 */
function pauseOf(space: SpaceRow | null): PauseInfo {
  if (!space) return { paused: false, code: '', reason: '' }
  const raw = space.pause
  let code = ''
  let reason = ''
  if (raw && typeof raw === 'object') {
    code = text(raw.code)
    reason = text(raw.reason) || text(raw.message)
  } else if (typeof raw === 'string') {
    code = raw.trim()
  }
  const paused = space.paused === true || space.status === 'paused' || !!raw
  if (!paused) return { paused: false, code: '', reason: '' }
  const label = embedErrorLabel(code)
  const readable = reason && CJK_RE.test(reason) ? reason : ''
  return {
    paused: true,
    code,
    reason: readable || label || reason || '模型服务连续出错，重建已自动暂停',
  }
}
const pause = computed(() => pauseOf(current.value))

/** 作业错误归一化：优先后端中文标签，其次错误码标签，技术串只进详情。 */
function jobErrorOf(space: SpaceRow | null): ErrorView | null {
  const job = space?.job
  if (!job) return null
  const message = text(job.error)
  const code = text(job.error_code)
  const label = text(job.error_label)
  if (!message && !code && !label) return null
  const mapped = embedErrorLabel(code)
  const readableLabel = label && CJK_RE.test(label) ? label : ''
  const readableMessage = message && CJK_RE.test(message) ? message : ''
  const textValue = mapped || readableLabel || readableMessage
    || '这次重建没有完成：模型服务返回了错误。可以先点「检测」看看渠道是否可用，再重试。'
  const detail = [code && `错误码 ${code}`, message && message !== code ? message : '']
    .filter(Boolean)
    .join(' · ')
  return { text: textValue, detail }
}
const jobError = computed(() => jobErrorOf(current.value))

/** 请求失败的展示：不把异常类名或裸错误码当正文。 */
function apiErrorView(value: unknown): ErrorView {
  if (!(value instanceof ApiError)) {
    return { text: '操作没有成功，请稍后再试。', detail: errText(value) }
  }
  if (value.kind === 'network') return { text: value.message, detail: '' }
  const body = value.body ?? {}
  const code = text(body.error_code) || text(body.code) || text(body.error)
  const label = text(body.error_label) || text(body.message) || text(body.detail)
  const mapped = embedErrorLabel(code)
  const readable = label && CJK_RE.test(label) ? label : ''
  const textValue = mapped || readable || '操作没有成功，服务器拒绝了这次请求。可以先点「检测」确认渠道是否可用。'
  const detail = [code && `错误码 ${code}`, value.message].filter(Boolean).join(' · ')
  return { text: textValue, detail }
}

function probeOf(data: ProbePayload | null, model: string): ProbeResult {
  const ok = data?.ok === true
    || data?.success === true
    || data?.status === 'ok'
    || data?.status === 'success'
  const code = text(data?.error_code)
  const label = text(data?.error_label)
  const rawReason = label || text(data?.reason) || text(data?.message) || text(data?.error)
  const mapped = embedErrorLabel(code)
  const readable = rawReason && CJK_RE.test(rawReason) ? rawReason : ''
  const reason = ok
    ? readable
    : (readable || mapped || '检测失败')
  const detail = [code && `错误码 ${code}`, rawReason && rawReason !== code ? rawReason : '']
    .filter(Boolean)
    .join(' · ')
  return {
    model,
    ok,
    dimensions: numberOrNull(data?.dimensions) ?? numberOrNull(data?.dim),
    elapsedMs: numberOrNull(data?.elapsed_ms) ?? numberOrNull(data?.duration_ms),
    reason,
    detail,
  }
}

function lastProbeText(space: SpaceRow | null): string {
  if (!space) return '还没有检测记录'
  const at = formatHealthTime(space.last_probe_at)
  if (!at) return '还没有检测记录'
  const verdict = space.last_probe_ok === true ? '成功' : space.last_probe_ok === false ? '失败' : '未知结果'
  return `${at} · ${verdict}`
}

async function load(): Promise<void> {
  loading.value = true
  failed.value = false
  unavailable.value = false
  error.value = ''
  try {
    const data = await apiRequest<SpacesPayload>('GET', 'knowledge/embeddings/spaces')
    if (disposed) return
    payload.value = data
    if (data.remote_egress?.notice) remoteNotice.value = data.remote_egress.notice
    schedulePoll()
  } catch (e) {
    if (disposed) return
    if (isUnavailable(e)) {
      unavailable.value = true
    } else {
      failed.value = true
      error.value = errText(e)
    }
  } finally {
    if (!disposed) loading.value = false
  }
}

function reload(): void {
  void load()
}
function schedulePoll(): void {
  if (disposed) return
  if (pollTimer) clearTimeout(pollTimer)
  if (!running.value) return
  pollTimer = setTimeout(() => {
    pollTimer = null
    void load()
  }, 1200)
}

/** 检测当前空间：手动探测一次，成功会解除后端暂停。 */
async function detect(): Promise<void> {
  const space = current.value
  if (!space || probing.value || busy.value) return
  probing.value = true
  actionError.value = null
  probeResult.value = null
  try {
    const data = await apiRequest<ProbePayload>(
      'POST', `knowledge/embeddings/spaces/${encodeURIComponent(space.space_id)}/probe`,
    )
    probeResult.value = probeOf(data ?? null, space.model)
    await load()
  } catch (e) {
    const view = apiErrorView(e)
    probeResult.value = {
      model: space.model,
      ok: false,
      dimensions: null,
      elapsedMs: null,
      reason: view.text,
      detail: view.detail,
    }
  } finally {
    probing.value = false
  }
}

async function retryJob(): Promise<void> {
  const job = current.value?.job
  if (!job || busy.value) return
  actionError.value = null
  busy.value = true
  try {
    const next = await apiRequest<SpaceJob>(
      'POST', `knowledge/embeddings/jobs/${encodeURIComponent(job.job_id)}/retry`,
    )
    await load()
    if (next.status === 'queued' || next.status === 'running') schedulePoll()
  } catch (e) {
    actionError.value = apiErrorView(e)
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  void load()
})
onUnmounted(() => {
  disposed = true
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
})
</script>

<template>
  <section class="settings-card embedding-space-card" data-testid="embedding-space-panel">
    <div class="sec-head">
      <div class="sec-title">
        向量模型<span class="sec-sub">来自配置文件 · 更换后重启自动重建 · 这里只看状态</span>
      </div>
      <div class="spacer"></div>
      <button type="button" class="btn-sm" :disabled="loading" @click="reload">刷新</button>
    </div>

    <div class="egress-note" data-testid="embedding-egress-notice">⚠ {{ remoteNotice }}</div>

    <div v-if="loading && !payload" class="hint">正在读取向量空间…</div>
    <div v-else-if="unavailable" class="placeholder-hint">
      当前服务不支持向量空间状态查询。
    </div>
    <template v-else>
      <ErrorBanner v-if="failed" :message="error" />

      <div v-if="!current" class="hint" data-testid="embedding-empty">
        还没有向量空间。在 models.yaml（或 models.local.yaml）的 roles.embedding 绑定向量模型并重启服务后，会自动构建。
      </div>
      <template v-else>
        <div class="current-line" data-testid="embedding-active-model">
          <span class="hint">当前模型</span>
          <b class="mono">{{ modelText }}</b>
          <span class="hint">{{ current.dimensions }} 维</span>
          <span class="badge" :data-status="current.status" data-testid="embedding-status-label">
            {{ statusLabel(current.status) }}
          </span>
          <span class="hint">已存 {{ current.chunks ?? 0 }} 条资料的向量</span>
          <span
            v-if="current.model_available === false"
            class="badge badge-warn"
            data-testid="embedding-model-unavailable"
          >模型不可用</span>
        </div>
        <div class="hint" data-testid="embedding-config-hint">
          向量模型在配置文件里维护（roles.embedding）。更换模型后重启服务：启动时会清空旧向量并自动重新嵌入，旧向量不保留；需要留底请先用备份功能。
        </div>

        <div v-if="progressLabel(current)" class="progress" role="status" data-testid="embedding-progress">
          {{ progressLabel(current) }}
        </div>
        <div
          v-else-if="current.job?.status === 'canceled' || current.job?.status === 'cancelled'"
          class="hint"
          data-testid="embedding-job-cancelled"
        >上次重建已取消</div>

        <div
          v-if="current.model_available === false"
          class="hint warn"
          data-testid="embedding-model-unavailable-hint"
        >
          这个空间用的模型渠道已删除或已停用，搜索会改用关键词匹配；在渠道管理重新启用该渠道或模型即可恢复。
        </div>

        <div v-if="pause.paused" class="pause-banner" role="status" data-testid="embedding-pause-banner">
          <span class="pause-tag">已暂停</span>
          <span class="pause-reason">{{ pause.reason }}</span>
          <span class="hint">最近检测：{{ lastProbeText(current) }}</span>
          <span class="hint">先点「检测」，检测成功会自动解除暂停。</span>
          <details v-if="pause.code" class="err-detail">
            <summary>详情</summary>
            <div class="mono">错误码 {{ pause.code }}</div>
          </details>
        </div>
        <div
          v-else-if="current.last_probe_at"
          class="hint"
          data-testid="embedding-row-last-probe"
        >最近检测：{{ lastProbeText(current) }}</div>

        <template v-if="jobError">
          <div class="job-error" data-testid="embedding-job-error">{{ jobError.text }}</div>
          <details v-if="jobError.detail" class="err-detail">
            <summary>详情</summary>
            <div class="mono">{{ jobError.detail }}</div>
          </details>
        </template>

        <div class="actions">
          <button
            type="button"
            class="btn-sm"
            data-testid="embedding-probe"
            :disabled="probing || busy"
            @click="detect"
          >{{ probing ? '检测中…' : '检测' }}</button>
          <button
            v-if="retryable(current)"
            type="button"
            class="btn-sm"
            data-testid="embedding-retry"
            :disabled="busy"
            @click="retryJob"
          >重试</button>
        </div>

        <div
          v-if="probeResult"
          class="probe-result"
          :class="probeResult.ok ? 'is-ok' : 'is-bad'"
          role="status"
          data-testid="embedding-probe-result"
        >
          <b>{{ probeResult.ok ? '检测成功' : '检测失败' }}</b>
          <span class="mono">{{ probeResult.model }}</span>
          <span v-if="probeResult.dimensions !== null">维度 {{ probeResult.dimensions }}</span>
          <span v-if="probeResult.elapsedMs !== null">耗时 {{ probeResult.elapsedMs }} ms</span>
          <span v-if="probeResult.reason">{{ probeResult.reason }}</span>
          <details v-if="probeResult.detail" class="err-detail">
            <summary>详情</summary>
            <div class="mono">{{ probeResult.detail }}</div>
          </details>
        </div>

        <div v-if="archivedCount" class="hint" data-testid="embedding-archived-count">
          另有 {{ archivedCount }} 个旧模型的空间已归档（向量已清空，不参与检索）。
        </div>

        <div v-if="actionError" class="md-err" role="alert" data-testid="embedding-action-error">
          {{ actionError.text }}
          <details v-if="actionError.detail" class="err-detail">
            <summary>详情</summary>
            <div class="mono">{{ actionError.detail }}</div>
          </details>
        </div>
      </template>
    </template>
  </section>
</template>

<style scoped>
.embedding-space-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.egress-note {
  padding: 7px 10px;
  border-radius: var(--radius-sm);
  background: var(--tag-bg);
  color: var(--text-dim);
  font-size: 11.5px;
  line-height: 1.6;
}
.sec-head { display: flex; align-items: center; gap: 8px; }
.sec-title { font-size: 14px; font-weight: 600; color: var(--text-hi); }
.sec-sub { margin-left: 8px; color: var(--text-dim); font-size: 11.5px; font-weight: 400; }
.spacer { flex: 1; }
.btn-sm {
  padding: 4px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--card-bg);
  color: var(--text);
  font-size: 12px;
  cursor: pointer;
}
.btn-sm:disabled { opacity: .5; cursor: default; }
.current-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
}
.mono { font-family: var(--mono, ui-monospace, monospace); }
.badge {
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 11px;
  background: var(--tag-bg);
  color: var(--text);
}
.badge[data-status='active'] { background: var(--badge-ok-bg); color: var(--success); }
.badge[data-status='ready'],
.badge[data-status='building'] { background: var(--chip-accent-bg); color: var(--accent); }
.badge[data-status='failed'] { background: var(--cc-wash); color: var(--danger); }
.badge-warn { background: var(--conflict-bg); color: var(--warn); }
.hint { color: var(--text-dim); font-size: 12px; line-height: 1.6; }
.hint.warn { color: var(--warn); }
.progress { color: var(--accent); font-size: 12px; font-variant-numeric: tabular-nums; }
.pause-banner {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  align-items: center;
  padding: 7px 10px;
  border: 1px solid var(--warn);
  border-radius: var(--radius-sm);
  background: var(--conflict-bg);
  color: var(--text);
  font-size: 12px;
  line-height: 1.6;
}
.pause-tag { color: var(--warn); font-weight: 600; }
.pause-reason { color: var(--text-hi); }
.job-error, .md-err {
  padding: 7px 10px;
  border: 1px solid var(--danger);
  border-radius: var(--radius-sm);
  background: var(--cc-wash);
  color: var(--danger);
  font-size: 12px;
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.err-detail { color: var(--text-dim); font-size: 11px; }
.actions { display: flex; gap: 8px; flex-wrap: wrap; }
.probe-result {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  padding: 7px 10px;
  border-radius: var(--radius-sm);
  font-size: 12px;
  line-height: 1.6;
}
.probe-result.is-ok { border: 1px solid var(--success); color: var(--success); }
.probe-result.is-bad { border: 1px solid var(--danger); color: var(--danger); }
</style>
