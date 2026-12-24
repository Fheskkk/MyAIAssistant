<script setup lang="ts">
/**
 * 向量空间卡：构建 · 切换 · 检测 · 暂停状态。
 *
 * 后端契约（/knowledge/embeddings/*）：
 * - GET  spaces：每行可带 `error_code` / `error_label`、`pause`（对象或布尔）、
 *   `paused`、`last_probe_at` / `last_probe_ok`、作业的 `batch_size`；
 * - POST spaces：提交 provider / model / batch_size，返回作业；改批大小会取消旧作业
 *   并按新批大小从缺口继续；
 * - POST spaces/{id}/probe：单次探测。成功会解除后端暂停，失败给出原因与错误码。
 *
 * 界面规则：三个控件都有可见标签；暂停时禁止构建并指向「检测」；构建错误按
 * error_code 显示中文，技术码只进「详情」；不把异常类名直接甩给用户。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { apiRequest, ApiError } from '../../api/client'
import ErrorBanner from '../../components/ErrorBanner.vue'
import { errorCodeLabel, formatHealthTime, library } from '../../stores/modelAdmin'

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
  libraries?: string[]
  library_names?: string[]
  library_count?: number
  batch_size?: number | null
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

/** 暂停态归一化后的视图（后端可能是对象、布尔或字符串）。 */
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
  '构建或切换时，知识片段正文会发送到所绑定的远程 embedding 服务商；请确认文本外发符合你的隐私要求。'
const DEFAULT_BATCH_SIZE = '1'
const BATCH_HINT =
  '默认 1，只影响本次构建或切换补齐每次请求发送多少片段，越大越快但更容易超时或触发上游长度限制，不影响向量结果'
const STATUS_LABELS: Record<string, string> = {
  building: '构建中',
  ready: '已就绪',
  active: '当前使用',
  archived: '已归档 · 只读',
  failed: '构建失败',
  paused: '已暂停',
  cancelled: '已取消',
  canceled: '已取消',
}
/** 向量构建/检测常见错误码补充分类；通用码回落到渠道健康同一份标签。 */
const EMBED_ERROR_LABELS: Record<string, string> = {
  invalid_model: '这个渠道里没有该 embedding 模型',
  invalid_batch_size: '批大小无效（需要 1 以上的整数）',
  invalid_dimensions: '该模型无法确定向量维度',
  dimensions_unavailable: '读不到该模型的向量维度',
  embedder_unavailable: 'embedding 服务不可用（渠道未配置或密钥缺失）',
  space_archived: '这个空间已归档，只能读不能重建',
  space_in_use: '这个向量空间仍被知识库使用，不能归档或清理',
  embedding_space_incompatible: '目标向量空间不可用或不兼容',
  space_identity_mismatch: '同名模型的向量维度与已有空间不一致',
  space_paused: '空间已暂停：上游连续失败',
  embedding_paused: '向量空间已暂停：请先点「检测」',
  job_running: '已有任务在运行，请等待完成',
  interrupted_by_restart: '服务重启，任务已中断，请重试',
  switch_failed: '向量空间切换失败，请重试',
  batch_too_large: '单批片段太多，上游拒绝了请求',
  payload_too_large: '单批片段太多，请求体超过上游限制',
  embedding_timeout: '上游超时：这一批片段太久没有返回',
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
const busy = ref('')
// 单飞：同一时刻只允许一次检测，记下正在检测的空间
const probingId = ref('')
const probing = computed(() => probingId.value !== '')
const probeResult = ref<ProbeResult | null>(null)
const buildNote = ref('')
const payload = ref<SpacesPayload | null>(null)
const remoteNotice = ref(DEFAULT_EGRESS_NOTICE)
// number 输入框的 v-model 会自动转数字，这里统一按字符串收敛
const form = ref({ provider: '', model: '', batch_size: DEFAULT_BATCH_SIZE as string | number })
/** 用户是否动过批大小（运行中的作业没有 batch_size 时用来判断「改了」）。 */
const batchTouched = ref(false)
let pollTimer: ReturnType<typeof setTimeout> | null = null

const spaces = computed<SpaceRow[]>(() => payload.value?.spaces ?? [])
const defaultSpaceId = computed<string>(() => (
  payload.value?.default_space_id ?? payload.value?.active_space_id ?? ''))
const activeSpace = computed<SpaceRow | null>(() => {
  const id = defaultSpaceId.value
  return spaces.value.find((space) => space.space_id === id)
    ?? spaces.value.find((space) => space.is_default === true)
    ?? spaces.value.find((space) => space.status === 'active')
    ?? null
})

function isDefaultSpace(space: SpaceRow): boolean {
  if (space.is_default === true) return true
  return !!defaultSpaceId.value && space.space_id === defaultSpaceId.value
}

function libraryBindingText(space: SpaceRow): string {
  const list = Array.isArray(space.libraries) ? space.libraries : []
  const names = Array.isArray(space.library_names) && space.library_names.length
    ? space.library_names : list
  const count = typeof space.library_count === 'number' ? space.library_count : names.length
  if (!count) return '未被知识库单独绑定'
  if (!names.length) return `被 ${count} 个知识库单独绑定`
  return `被 ${count} 个知识库单独绑定：${names.join('、')}`
}

/** 渠道/模型候选 = 模型库中已入库的「向量」类模型（模型名不含渠道前缀）。 */
const vectorModels = computed(() => library.value.filter((model) => model.category === '向量'))
const channelOptions = computed(() => {
  const names = new Set(vectorModels.value.map((model) => model.provider))
  // 激活空间可能早于模型库存在：保留其渠道，确保能直接重建/重试。
  const active = activeSpace.value
  if (active?.provider) names.add(active.provider)
  return [...names].sort()
})
const modelOptions = computed(() => {
  const provider = form.value.provider
  if (!provider) return []
  const names = vectorModels.value
    .filter((model) => model.provider === provider)
    .map((model) => model.model)
  const active = activeSpace.value
  if (active && active.provider === provider && !names.includes(active.model)) {
    names.unshift(active.model)
  }
  return names
})

/** 当前表单指向的已有空间：检测与暂停判定都以它为对象。 */
const targetSpace = computed<SpaceRow | null>(() => {
  const model = form.value.model.trim()
  if (!model) return null
  const provider = form.value.provider.trim()
  return spaces.value.find((space) => (
    space.model === model && (!provider || (space.provider ?? '') === provider)
  )) ?? spaces.value.find((space) => space.model === model) ?? null
})
const targetPause = computed<PauseInfo>(() => (
  targetSpace.value ? pauseOf(targetSpace.value) : { paused: false, code: '', reason: '' }
))
const targetLastProbe = computed(() => (
  targetSpace.value ? lastProbeText(targetSpace.value) : '还没有检测记录'
))
const batchValue = computed<number | null>(() => {
  const value = Number(batchText())
  return Number.isInteger(value) && value > 0 ? value : null
})
const runningJobs = computed<SpaceJob[]>(() => spaces.value
  .map((space) => space.job)
  .filter((job): job is SpaceJob => !!job && (job.status === 'queued' || job.status === 'running')))

/** 批大小改动提示：只在确有作业在跑、且批大小与作业不同的时候出现。 */
const batchChangeHint = computed(() => {
  const running = runningJobs.value
  if (!running.length || batchValue.value === null) return ''
  if (!batchTouched.value) return ''
  const sizes = running.map((job) => numberOrNull(job.batch_size))
  const known = sizes.filter((size): size is number => size !== null)
  const changed = known.length ? known.some((size) => size !== batchValue.value) : true
  if (!changed) return ''
  return `当前有构建任务在跑：点「开始构建」会取消旧任务，新任务按批大小 ${batchValue.value} 继续未完成部分，已完成的片段不重算。`
})

const canProbe = computed(() => !!targetSpace.value && !probing.value && !busy.value)
const probeDisabledHint = computed(() => {
  if (probing.value) return '正在检测…'
  if (busy.value) return '有操作正在进行，稍候再检测'
  if (!form.value.model.trim()) return '先选择渠道与 embedding 模型，再检测'
  if (!targetSpace.value) return '这套渠道与模型还没有空间，先构建一次再检测'
  return '发一次最小请求，确认渠道、密钥与向量维度是否可用'
})
const buildDisabled = computed(() => (
  !!busy.value || probing.value || targetPause.value.paused
))

function errText(value: unknown): string {
  return value instanceof Error ? value.message : String(value)
}
function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}
/** 批大小输入值（number 输入框会回传数字，统一按字符串读）。 */
function batchText(): string {
  return String(form.value.batch_size ?? '').trim()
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
  if (job.status === 'queued') return job.kind === 'switch' ? '等待切换' : '等待构建'
  if (!job.total) {
    return job.kind === 'switch' ? '正在统计需要补齐的知识片段…' : '正在统计知识片段…'
  }
  return `${job.processed}/${job.total} · ${progress(space)}%`
}
const switchJobRunning = computed(() => spaces.value.some((space) => (
  space.job?.kind === 'switch'
  && (space.job.status === 'queued' || space.job.status === 'running')
)))
function switchable(space: SpaceRow): boolean {
  if (isDefaultSpace(space)) return false
  // 非默认的 active 空间（被知识库绑定后激活）也可以设为默认空间
  return space.status === 'ready' || space.status === 'archived'
    || space.status === 'active'
}
function retryable(space: SpaceRow): boolean {
  return space.job?.status === 'failed'
}

/** 错误码 → 中文；未收录返回空串（调用方改用兜底文案，把码放详情）。 */
function embedErrorLabel(code: string): string {
  if (!code) return ''
  const mapped = EMBED_ERROR_LABELS[code] ?? errorCodeLabel(code)
  return mapped && mapped !== code ? mapped : ''
}

/** 暂停态归一化：对象 / 布尔 / 字符串三种形态都读得懂。 */
function pauseOf(space: SpaceRow): PauseInfo {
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
    reason: readable || label || reason || '上游连续失败，构建已自动暂停',
  }
}

/** 作业错误归一化：优先后端中文标签，其次错误码标签，技术串只进详情。 */
function jobErrorOf(space: SpaceRow): ErrorView | null {
  const job = space.job
  if (!job) return null
  const message = text(job.error)
  const code = text(job.error_code)
  const label = text(job.error_label)
  if (!message && !code && !label) return null
  const mapped = embedErrorLabel(code)
  const readableLabel = label && CJK_RE.test(label) ? label : ''
  const readableMessage = message && CJK_RE.test(message) ? message : ''
  const textValue = mapped || readableLabel || readableMessage
    || '这次构建没有完成：上游返回了错误。可以先点「检测」看看渠道是否可用，再重试。'
  const detail = [code && `错误码 ${code}`, message && message !== code ? message : '']
    .filter(Boolean)
    .join(' · ')
  return { text: textValue, detail }
}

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

function probeOf(data: ProbePayload | null): ProbeResult {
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
    : (readable || mapped || (rawReason || code ? '检测失败，服务端没有给出可读原因' : '检测失败'))
  const detail = [code && `错误码 ${code}`, rawReason && rawReason !== code ? rawReason : '']
    .filter(Boolean)
    .join(' · ')
  return {
    model: form.value.model.trim(),
    ok,
    dimensions: numberOrNull(data?.dimensions) ?? numberOrNull(data?.dim),
    elapsedMs: numberOrNull(data?.elapsed_ms) ?? numberOrNull(data?.duration_ms),
    reason,
    detail,
  }
}

function lastProbeText(space: SpaceRow): string {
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
    payload.value = data
    if (data.remote_egress?.notice) remoteNotice.value = data.remote_egress.notice
    if (!form.value.model && activeSpace.value) {
      const active = activeSpace.value
      form.value.provider = active.provider
        || library.value.find((model) => model.model === active.model)?.provider
        || ''
      form.value.model = active.model
    }
    schedulePoll()
  } catch (e) {
    if (isUnavailable(e)) {
      unavailable.value = true
    } else {
      failed.value = true
      error.value = errText(e)
    }
  } finally {
    loading.value = false
  }
}

function reload(): void {
  void load()
}
function schedulePoll(): void {
  if (pollTimer) clearTimeout(pollTimer)
  const running = spaces.value.some((space) => (
    space.job?.status === 'queued' || space.job?.status === 'running'
  ))
  if (!running) return
  pollTimer = setTimeout(() => {
    pollTimer = null
    void load().then(() => {
      const stillRunning = spaces.value.some((space) => (
        space.job?.status === 'queued' || space.job?.status === 'running'
      ))
      if (stillRunning) schedulePoll()
    })
  }, 1200)
}

function onProviderChange(): void {
  if (!modelOptions.value.includes(form.value.model)) form.value.model = ''
  if (!form.value.model && modelOptions.value.length === 1) {
    form.value.model = modelOptions.value[0]
  }
}
watch(() => form.value.provider, onProviderChange)
watch(() => form.value.batch_size, () => {
  batchTouched.value = true
})

async function startBuild(): Promise<void> {
  if (busy.value) return
  actionError.value = null
  buildNote.value = ''
  const provider = form.value.provider.trim()
  const model = form.value.model.trim()
  if (!provider) {
    actionError.value = { text: '请选择渠道。', detail: '' }
    return
  }
  if (!model) {
    actionError.value = { text: '请选择 embedding 模型。', detail: '' }
    return
  }
  if (targetSpace.value && pauseOf(targetSpace.value).paused) {
    const pause = pauseOf(targetSpace.value)
    actionError.value = {
      text: '这个空间处于暂停状态，先点「检测」；检测成功后会自动解除暂停，再开始构建。',
      detail: pause.code ? `错误码 ${pause.code}` : '',
    }
    return
  }
  const batchSize = Number(batchText() || DEFAULT_BATCH_SIZE)
  if (!Number.isInteger(batchSize) || batchSize <= 0) {
    actionError.value = { text: '批大小需要 1 以上的整数（默认 1）。', detail: '' }
    return
  }
  const replacing = runningJobs.value.length > 0
  busy.value = 'build'
  try {
    // 维度随模型固定：由后端探测，前端不提交 dimensions。
    const job = await apiRequest<SpaceJob>('POST', 'knowledge/embeddings/spaces', {
      provider,
      model,
      batch_size: batchSize,
    })
    if (replacing) {
      buildNote.value = `旧任务已取消，新任务按批大小 ${batchSize} 从缺口继续，已完成的片段不重算。`
    }
    await load()
    if (job.status === 'queued' || job.status === 'running') schedulePoll()
  } catch (e) {
    actionError.value = apiErrorView(e)
  } finally {
    busy.value = ''
  }
}

/** 检测指定空间：手动探测一次，成功会解除后端暂停。 */
async function detect(space: SpaceRow | null): Promise<void> {
  if (!space || probing.value || busy.value) return
  probingId.value = space.space_id
  actionError.value = null
  probeResult.value = null
  try {
    const data = await apiRequest<ProbePayload>(
      'POST', `knowledge/embeddings/spaces/${encodeURIComponent(space.space_id)}/probe`,
    )
    probeResult.value = { ...probeOf(data ?? null), model: space.model }
    await load()
    if (probeResult.value.ok) buildNote.value = ''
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
    probingId.value = ''
  }
}

function detectTarget(): void {
  void detect(targetSpace.value)
}

async function switchSpace(spaceId: string): Promise<void> {
  if (busy.value) return
  actionError.value = null
  buildNote.value = ''
  const batchSize = Number(batchText() || DEFAULT_BATCH_SIZE)
  if (!Number.isInteger(batchSize) || batchSize <= 0) {
    actionError.value = { text: '批大小需要 1 以上的整数（默认 1）。', detail: '' }
    return
  }
  busy.value = `switch:${spaceId}`
  try {
    const job = await apiRequest<SpaceJob>(
      'POST',
      `knowledge/embeddings/spaces/${encodeURIComponent(spaceId)}/switch`,
      { batch_size: batchSize },
    )
    if (job.status === 'queued' || job.status === 'running') {
      buildNote.value = '已在后台开始补齐并切换默认空间，进度会自动刷新；完成后新空间生效。'
    }
    await load()
  } catch (e) {
    actionError.value = apiErrorView(e)
  } finally {
    busy.value = ''
  }
}

async function retryJob(jobId: string): Promise<void> {
  if (busy.value) return
  actionError.value = null
  busy.value = `retry:${jobId}`
  try {
    const job = await apiRequest<SpaceJob>(
      'POST', `knowledge/embeddings/jobs/${encodeURIComponent(jobId)}/retry`,
    )
    await load()
    if (job.status === 'queued' || job.status === 'running') schedulePoll()
  } catch (e) {
    actionError.value = apiErrorView(e)
  } finally {
    busy.value = ''
  }
}

onMounted(() => {
  void load()
})
onUnmounted(() => {
  if (pollTimer) clearTimeout(pollTimer)
})
</script>

<template>
  <section class="settings-card embedding-space-card" data-testid="embedding-space-panel">
    <div class="sec-head">
      <div class="sec-title">
        向量空间<span class="sec-sub">embedding 构建 · 切换 · 旧空间只读保留</span>
      </div>
      <div class="spacer"></div>
      <button type="button" class="btn-sm" :disabled="loading" @click="reload">刷新</button>
    </div>

    <div class="egress-note" data-testid="embedding-egress-notice">⚠ {{ remoteNotice }}</div>

    <!-- 首次读取才占位；刷新/轮询时保留内容，避免输入框被卸载丢焦点 -->
    <div v-if="loading && !payload" class="hint">正在读取向量空间…</div>
    <div v-else-if="unavailable" class="placeholder-hint">
      当前后端未提供向量空间管理（需要 PG 检索装配）。
    </div>
    <template v-else>
      <ErrorBanner v-if="failed" :message="error" />

      <div class="active-line" data-testid="embedding-active-model">
        <span class="hint">当前激活</span>
        <b class="mono">
          {{ activeSpace ? `${activeSpace.model} · ${activeSpace.dimensions} 维` : '未激活（BM25 单路）' }}
        </b>
      </div>

      <div v-if="!spaces.length" class="hint">
        还没有向量空间——选择渠道与向量模型后开始构建。
      </div>
      <ul v-else class="space-list">
        <li
          v-for="space in spaces"
          :key="space.space_id"
          class="space-row"
          data-testid="embedding-space-row"
        >
          <div class="sr-main">
            <template v-if="!isDefaultSpace(space)">
              <span class="mono sr-model">{{ space.model }}</span>
              <span class="hint">{{ space.dimensions }} 维</span>
            </template>
            <span v-if="isDefaultSpace(space)" class="badge badge-default" data-testid="embedding-default-badge">默认空间</span>
            <span class="hint">已保存 {{ space.chunks ?? 0 }} 个片段向量</span>
            <span class="badge" :data-status="space.status">{{ statusLabel(space.status) }}</span>
            <span
              v-if="space.model_available === false"
              class="badge badge-warn"
              data-testid="embedding-model-unavailable"
            >模型不可用</span>
            <span v-if="progressLabel(space)" class="progress" role="status">
              {{ progressLabel(space) }}
            </span>
            <span
              v-else-if="space.job?.status === 'cancelled' || space.job?.status === 'canceled'"
              class="hint"
              data-testid="embedding-job-cancelled"
            >上次构建已取消</span>
          </div>
          <div class="hint sr-libraries" data-testid="embedding-space-libraries">
            {{ libraryBindingText(space) }}
          </div>
          <div
            v-if="space.model_available === false"
            class="hint sr-warn"
            data-testid="embedding-model-unavailable-hint"
          >
            该空间绑定的模型渠道已不存在或已停用：检索会退回关键词（BM25），
            可在「知识库」里把相关库改回跟随默认空间，或重新绑定可用空间后重建。
          </div>

          <div v-if="pauseOf(space).paused" class="sr-pause" data-testid="embedding-row-pause">
            <span>{{ pauseOf(space).reason }}</span>
            <span class="hint">最近检测：{{ lastProbeText(space) }}</span>
          </div>
          <div
            v-else-if="space.last_probe_at"
            class="hint"
            data-testid="embedding-row-last-probe"
          >最近检测：{{ lastProbeText(space) }}</div>

          <template v-if="jobErrorOf(space)">
            <div class="job-error" data-testid="embedding-job-error">
              {{ jobErrorOf(space)!.text }}
            </div>
            <details v-if="jobErrorOf(space)!.detail" class="err-detail">
              <summary>详情</summary>
              <div class="mono">{{ jobErrorOf(space)!.detail }}</div>
            </details>
          </template>

          <div class="sr-actions">
            <button
              v-if="pauseOf(space).paused || retryable(space)"
              type="button"
              class="btn-sm"
              data-testid="embedding-row-probe"
              :disabled="probing || !!busy"
              @click="detect(space)"
            >{{ probingId === space.space_id ? '检测中…' : '检测' }}</button>
            <button
              v-if="switchable(space)"
              type="button"
              class="btn-sm"
              data-testid="embedding-switch"
              :disabled="!!busy || switchJobRunning"
              @click="switchSpace(space.space_id)"
            >{{ switchJobRunning && space.job?.kind === 'switch' && (space.job.status === 'queued' || space.job.status === 'running') ? '切换中…' : '设为默认空间' }}</button>
            <button
              v-if="retryable(space)"
              type="button"
              class="btn-sm"
              data-testid="embedding-retry"
              :disabled="!!busy"
              @click="retryJob(space.job!.job_id)"
            >重试</button>
          </div>
        </li>
      </ul>

      <div v-if="!vectorModels.length && !channelOptions.length" class="hint">
        渠道里还没有「向量」类型的模型——先到「渠道管理」展开渠道添加模型，并把 embedding 模型的类型标为「向量」。
      </div>

      <div class="build-grid">
        <div class="build-field">
          <label class="mm-label" for="embedding-provider">渠道</label>
          <select
            id="embedding-provider"
            v-model="form.provider"
            class="mm-input mm-input--select"
            data-testid="embedding-provider-select"
          >
            <option value="" disabled>选择渠道</option>
            <option v-for="name in channelOptions" :key="name" :value="name">{{ name }}</option>
          </select>
          <p class="mm-hint">提供 embedding 服务的渠道，来自「渠道管理」。</p>
        </div>
        <div class="build-field">
          <label class="mm-label" for="embedding-model">embedding 模型</label>
          <select
            id="embedding-model"
            v-model="form.model"
            class="mm-input mm-input--select mm-input--mono"
            data-testid="embedding-model-select"
            :disabled="!form.provider || !modelOptions.length"
          >
            <option value="" disabled>选择模型</option>
            <option v-for="name in modelOptions" :key="name" :value="name">{{ name }}</option>
          </select>
          <p class="mm-hint">候选是该渠道里「向量」类型的模型；向量维度由它自动探测。</p>
        </div>
        <div class="build-field build-field--batch">
          <label class="mm-label" for="embedding-batch">批大小</label>
          <input
            id="embedding-batch"
            v-model="form.batch_size"
            class="mm-input mm-input--mono"
            data-testid="embedding-batch-input"
            type="number"
            min="1"
            step="1"
          />
        </div>
      </div>
      <p class="mm-hint batch-note" data-testid="embedding-batch-note">{{ BATCH_HINT }}</p>

      <div
        v-if="targetPause.paused"
        class="pause-banner"
        role="status"
        data-testid="embedding-pause-banner"
      >
        <span class="pause-tag">已暂停</span>
        <span class="pause-reason">{{ targetPause.reason }}</span>
        <span class="hint">最近检测：{{ targetLastProbe }}</span>
        <span class="pause-next">先点「检测」，检测成功会自动解除暂停，然后才能继续构建。</span>
        <details v-if="targetPause.code" class="err-detail">
          <summary>详情</summary>
          <div class="mono">错误码 {{ targetPause.code }}</div>
        </details>
      </div>

      <div v-if="batchChangeHint" class="batch-hint" data-testid="embedding-batch-hint">
        {{ batchChangeHint }}
      </div>

      <div class="build-actions">
        <button
          type="button"
          class="btn-sm probe-btn"
          data-testid="embedding-probe"
          :disabled="!canProbe"
          :title="probeDisabledHint"
          @click="detectTarget"
        >{{ probing ? '检测中…' : '检测' }}</button>
        <button
          type="button"
          class="send-btn settings-primary"
          data-testid="embedding-build"
          :disabled="buildDisabled"
          @click="startBuild"
        >{{ busy === 'build' ? '提交中…' : '开始构建' }}</button>
        <span class="hint build-actions-hint">{{ targetPause.paused ? '已暂停：先检测' : probeDisabledHint }}</span>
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

      <div v-if="buildNote" class="build-note" data-testid="embedding-build-note">{{ buildNote }}</div>

      <div v-if="actionError" class="md-err" role="alert" data-testid="embedding-action-error">
        {{ actionError.text }}
        <details v-if="actionError.detail" class="err-detail">
          <summary>详情</summary>
          <div class="mono">{{ actionError.detail }}</div>
        </details>
      </div>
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
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--conflict-bg);
  color: var(--warn);
  font-size: 12px;
  line-height: 1.5;
}
.active-line {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
}
.space-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.space-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 10px;
  border: 1px solid var(--border-dim);
  border-radius: 8px;
}
.sr-main {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 13px;
}
.sr-model {
  font-weight: 600;
}
.sr-pause {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  color: var(--warn);
  font-size: 12px;
  line-height: 1.55;
}
.sr-warn {
  color: var(--warn);
  font-size: 12px;
  line-height: 1.55;
}
.badge-warn {
  background: var(--conflict-bg);
  color: var(--warn);
}
.badge {
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--tag-bg);
  color: var(--text-dim);
  font-size: 11px;
}
.badge[data-status='active'] {
  background: var(--badge-ok-bg);
  color: var(--success);
}
.badge-default {
  background: var(--badge-ok-bg);
  color: var(--accent-warm, var(--success));
}
.badge[data-status='failed'] {
  background: var(--cc-wash);
  color: var(--danger);
}
.badge[data-status='paused'] {
  background: var(--conflict-bg);
  color: var(--warn);
}
.badge[data-status='archived'] {
  background: var(--tag-bg);
}
.progress {
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.job-error {
  color: var(--danger);
  font-size: 12px;
  line-height: 1.55;
}
.sr-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.build-grid {
  display: grid;
  grid-template-columns: minmax(0, 0.85fr) minmax(0, 1.25fr) minmax(132px, 0.6fr);
  gap: 12px;
  align-items: start;
  margin-top: 4px;
}
.build-field {
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.build-field .mm-label {
  margin-bottom: 5px;
}
.build-field .mm-hint {
  margin-top: 5px;
  font-size: 10.5px;
  line-height: 1.5;
}
.batch-note {
  margin: 0;
  font-size: 11px;
  line-height: 1.6;
}
.build-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.build-actions-hint {
  min-width: 0;
  flex: 1 1 200px;
}
.probe-btn {
  min-width: 62px;
}
.pause-banner {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 9px 11px;
  border: 1px solid var(--conflict-border);
  border-radius: var(--radius-md);
  background: var(--conflict-bg);
  color: var(--warn);
  font-size: 12px;
  line-height: 1.6;
}
.pause-tag {
  flex: none;
  padding: 1px 9px;
  border-radius: 999px;
  background: var(--warn);
  color: var(--bg-0);
  font-size: 11px;
  font-weight: 600;
}
.pause-reason {
  font-weight: 600;
}
.pause-next {
  flex: 1 1 220px;
  min-width: 0;
}
.batch-hint,
.build-note {
  padding: 8px 10px;
  border: 1px solid var(--border-dim);
  border-radius: var(--radius-md);
  background: var(--hover-wash);
  color: var(--text);
  font-size: 12px;
  line-height: 1.6;
}
.batch-hint {
  border-color: var(--conflict-border);
  background: var(--conflict-bg);
  color: var(--warn);
}
.probe-result {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid var(--border-dim);
  border-radius: var(--radius-md);
  font-size: 12px;
  line-height: 1.6;
}
.probe-result.is-ok {
  border-color: var(--success);
  background: var(--badge-ok-bg);
  color: var(--success);
}
.probe-result.is-bad {
  border-color: var(--danger);
  background: var(--cc-wash);
  color: var(--danger);
}
.err-detail {
  width: 100%;
  font-size: 11px;
  line-height: 1.6;
}
.err-detail summary {
  cursor: pointer;
  opacity: .8;
}
@media (max-width: 1020px) {
  .build-grid {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
  .build-field--batch {
    grid-column: 1 / -1;
  }
  .build-field--batch .mm-input {
    max-width: 180px;
  }
}
@media (max-width: 720px) {
  .build-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
