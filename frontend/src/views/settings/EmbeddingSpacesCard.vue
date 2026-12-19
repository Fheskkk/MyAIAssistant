<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { apiRequest } from '../../api/client'
import ErrorBanner from '../../components/ErrorBanner.vue'
import { library } from '../../stores/modelAdmin'

interface SpaceJob {
  job_id: string
  status: string
  processed: number
  total: number
  error?: string | null
}

interface SpaceRow {
  space_id: string
  provider?: string
  model: string
  dimensions: number
  metric?: string
  status: string
  chunks?: number
  job?: SpaceJob | null
}

interface RerankState {
  enabled: boolean
  model?: string | null
  state?: string | null
}

interface SpacesPayload {
  active_space_id?: string | null
  spaces?: SpaceRow[]
  rerank?: RerankState
  remote_egress?: { enabled?: boolean; notice?: string }
}

const DEFAULT_EGRESS_NOTICE =
  '构建或切换时，知识片段正文会发送到所绑定的远程 embedding 服务商；请确认文本外发符合你的隐私要求。'
const STATUS_LABELS: Record<string, string> = {
  building: '构建中',
  ready: '已就绪',
  active: '当前使用',
  archived: '已归档 · 只读',
  failed: '构建失败',
}

const loading = ref(false)
const failed = ref(false)
const unavailable = ref(false)
const error = ref('')
const actionError = ref('')
const busy = ref('')
const payload = ref<SpacesPayload | null>(null)
const rerank = ref<RerankState>({ enabled: true })
const remoteNotice = ref(DEFAULT_EGRESS_NOTICE)
// 批大小默认 1：与服务端出厂默认同值（EMBEDDING_BATCH_SIZE / memory.yaml）。
// 标签与「检测」按钮属另一项前端任务，这里只对齐默认值。
const form = ref({ provider: '', model: '', batch_size: '1' })
let pollTimer: ReturnType<typeof setTimeout> | null = null

const spaces = computed<SpaceRow[]>(() => payload.value?.spaces ?? [])
const activeSpace = computed<SpaceRow | null>(() => {
  const id = payload.value?.active_space_id
  return spaces.value.find((space) => space.space_id === id)
    ?? spaces.value.find((space) => space.status === 'active')
    ?? null
})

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

function errText(value: unknown): string {
  return value instanceof Error ? value.message : String(value)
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
  if (job.status === 'queued') return '等待构建'
  if (!job.total) return '正在统计知识片段…'
  return `${job.processed}/${job.total} · ${progress(space)}%`
}
function switchable(space: SpaceRow): boolean {
  return space.status === 'ready' || space.status === 'archived'
}
function retryable(space: SpaceRow): boolean {
  return space.job?.status === 'failed'
}

async function loadRerank(): Promise<void> {
  try {
    rerank.value = await apiRequest<RerankState>('GET', 'config/rerank')
  } catch {
    // 精排设置在无 PG 管理面时天然缺席；保留声明式默认（不误报页面失败）
  }
}

async function load(): Promise<void> {
  loading.value = true
  failed.value = false
  unavailable.value = false
  error.value = ''
  try {
    const data = await apiRequest<SpacesPayload>('GET', 'knowledge/embeddings/spaces')
    payload.value = data
    if (data.rerank) rerank.value = data.rerank
    if (data.remote_egress?.notice) remoteNotice.value = data.remote_egress.notice
    if (!form.value.model && activeSpace.value) {
      const active = activeSpace.value
      form.value.provider = active.provider
        || library.value.find((model) => model.model === active.model)?.provider
        || ''
      form.value.model = active.model
    }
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
  await loadRerank()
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

async function startBuild(): Promise<void> {
  if (busy.value) return
  actionError.value = ''
  const provider = form.value.provider.trim()
  const model = form.value.model.trim()
  if (!provider) {
    actionError.value = '请选择渠道（provider）。'
    return
  }
  if (!model) {
    actionError.value = '请选择 embedding 模型。'
    return
  }
  const batchSize = Number(form.value.batch_size)
  busy.value = 'build'
  try {
    // 维度随模型固定：由后端探测，前端不提交 dimensions。
    const job = await apiRequest<SpaceJob>('POST', 'knowledge/embeddings/spaces', {
      provider,
      model,
      batch_size: Number.isInteger(batchSize) && batchSize > 0 ? batchSize : undefined,
    })
    await load()
    if (job.status === 'queued' || job.status === 'running') schedulePoll()
  } catch (e) {
    actionError.value = errText(e)
  } finally {
    busy.value = ''
  }
}

async function switchSpace(spaceId: string): Promise<void> {
  if (busy.value) return
  actionError.value = ''
  busy.value = `switch:${spaceId}`
  try {
    await apiRequest('POST', `knowledge/embeddings/spaces/${encodeURIComponent(spaceId)}/switch`)
    await load()
  } catch (e) {
    actionError.value = errText(e)
  } finally {
    busy.value = ''
  }
}

async function retryJob(jobId: string): Promise<void> {
  if (busy.value) return
  actionError.value = ''
  busy.value = `retry:${jobId}`
  try {
    const job = await apiRequest<SpaceJob>(
      'POST', `knowledge/embeddings/jobs/${encodeURIComponent(jobId)}/retry`,
    )
    await load()
    if (job.status === 'queued' || job.status === 'running') schedulePoll()
  } catch (e) {
    actionError.value = errText(e)
  } finally {
    busy.value = ''
  }
}

async function toggleRerank(): Promise<void> {
  if (busy.value) return
  actionError.value = ''
  busy.value = 'rerank'
  try {
    rerank.value = await apiRequest<RerankState>(
      'PUT', 'config/rerank', { enabled: !rerank.value.enabled },
    )
  } catch (e) {
    actionError.value = errText(e)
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

    <div v-if="loading" class="hint">正在读取向量空间…</div>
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
            <template v-if="space.status !== 'active'">
              <span class="mono sr-model">{{ space.model }}</span>
              <span class="hint">{{ space.dimensions }} 维</span>
            </template>
            <span class="hint">已保存 {{ space.chunks ?? 0 }} 个片段向量</span>
            <span class="badge" :data-status="space.status">{{ statusLabel(space.status) }}</span>
            <span v-if="progressLabel(space)" class="progress" role="status">
              {{ progressLabel(space) }}
            </span>
          </div>
          <div v-if="space.job?.error" class="job-error" data-testid="embedding-job-error">
            {{ space.job.error }}
          </div>
          <div class="sr-actions">
            <button
              v-if="switchable(space)"
              type="button"
              class="btn-sm"
              data-testid="embedding-switch"
              :disabled="!!busy"
              @click="switchSpace(space.space_id)"
            >切换到此空间</button>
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
      <div class="build-row">
        <select
          v-model="form.provider"
          class="mm-input mm-input--select build-provider"
          data-testid="embedding-provider-select"
          aria-label="embedding 渠道"
        >
          <option value="" disabled>选择渠道</option>
          <option v-for="name in channelOptions" :key="name" :value="name">{{ name }}</option>
        </select>
        <select
          v-model="form.model"
          class="mm-input mm-input--select mm-input--mono build-model"
          data-testid="embedding-model-select"
          aria-label="embedding 模型"
          :disabled="!form.provider || !modelOptions.length"
        >
          <option value="" disabled>选择模型</option>
          <option v-for="name in modelOptions" :key="name" :value="name">{{ name }}</option>
        </select>
        <input
          v-model="form.batch_size"
          class="input mono"
          data-testid="embedding-batch-input"
          type="number"
          min="1"
          placeholder="批大小"
          aria-label="embedding batch size"
        />
        <button
          type="button"
          class="send-btn settings-primary"
          data-testid="embedding-build"
          :disabled="!!busy"
          @click="startBuild"
        >{{ busy === 'build' ? '提交中…' : '开始构建' }}</button>
      </div>
      <div class="hint">维度由所选 embedding 模型自动探测，无需手填。</div>

      <label class="rerank-row">
        <input
          type="checkbox"
          data-testid="rerank-toggle"
          :checked="rerank.enabled"
          :disabled="!!busy"
          @change="toggleRerank"
        />
        <span>精排（rerank）</span>
        <span class="hint">
          {{ rerank.enabled ? '已开启 · 与 embedding 重嵌相互独立' : '已关闭 · 仅融合序，不触发重嵌' }}
        </span>
      </label>

      <div v-if="actionError" class="md-err" role="alert">{{ actionError }}</div>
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
.badge[data-status='failed'] {
  background: var(--cc-wash);
  color: var(--danger);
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
}
.sr-actions {
  display: flex;
  gap: 8px;
}
.build-row {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  align-items: center;
}
.build-row .input {
  width: 150px;
}
.build-row .build-provider {
  width: 150px;
}
.build-row .build-model {
  width: 200px;
}
.rerank-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
}
</style>
