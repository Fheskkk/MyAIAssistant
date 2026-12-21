<script setup lang="ts">
/**
 * 重排服务状态卡（GET/PUT /config/rerank）。
 *
 * 重排是检索结果的专业重排服务，不再由聊天模型打分：本卡只负责展示状态、
 * 说明原因和提供总开关，不在这里选模型（模型绑定在上方「重排」用途下拉里）。
 * 服务端字段缺席/旧服务端只回 {enabled} 时按未知/未配置展示，不臆造状态。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { apiRequest } from '../../api/client'
import { formatHealthTime } from '../../stores/modelAdmin'

type RerankStateValue = 'enabled' | 'cooldown' | 'failed_last' | 'unconfigured' | 'off'

interface RerankError {
  code: string
  message: string
  at: string
}

interface RerankStatus {
  enabled: boolean | null
  model: string
  state: RerankStateValue | ''
  protocol: string
  reason: string
  error: RerankError | null
  retryAt: string
  cooldownSeconds: number | null
  available: boolean
}

const props = defineProps<{
  /** 当前角色绑定（GET /config/roles 的 roles.rerank）：状态接口缺模型时兜底显示。 */
  binding?: string
  /** GET /config/roles 的 availability.rerank：状态接口不可用时的后备来源。 */
  availability?: Record<string, unknown> | null
  /** 用途绑定保存成功后递增，触发重新读取状态。 */
  refreshKey?: number
  /** 用途卡上已经给出「重新选择」按钮时置 false，避免同一动作出现两次。 */
  showRechoose?: boolean
}>()

const emit = defineEmits<{ rechoose: [] }>()

const STATE_VALUES: readonly RerankStateValue[] = [
  'enabled', 'cooldown', 'failed_last', 'unconfigured', 'off',
]
const STATE_LABELS: Record<RerankStateValue, string> = {
  enabled: '正常',
  cooldown: '冷却中',
  failed_last: '上次失败',
  unconfigured: '未配置',
  off: '已关闭',
}
const STATE_TONES: Record<RerankStateValue, string> = {
  enabled: 'ok',
  cooldown: 'warn',
  failed_last: 'danger',
  unconfigured: 'warn',
  off: 'muted',
}
const REASON_TEXT: Record<string, string> = {
  unbound: '还没有绑定重排模型',
  protocol_unconfigured: '重排服务的协议还没有配置（渠道缺少调用地址或协议类型）',
  wrong_category: '绑定的模型分类不是「重排」',
  model_disabled: '绑定的渠道或模型已停用，请到「渠道管理」重新启用或改绑',
  client_invalid: '重排客户端配置无效（地址、密钥或协议参数不可用）',
}

const loading = ref(true)
const busy = ref(false)
const loadError = ref('')
const actionError = ref('')
const fetched = ref<RerankStatus | null>(null)

function text(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function parseError(raw: unknown): RerankError | null {
  if (typeof raw === 'string' && raw) return { code: '', message: raw, at: '' }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const rec = raw as Record<string, unknown>
  const error = {
    code: text(rec.code),
    message: text(rec.message),
    at: text(rec.at),
  }
  return error.code || error.message || error.at ? error : null
}

function deriveState(enabled: boolean | null, model: string): RerankStateValue | '' {
  if (enabled === false) return 'off'
  if (enabled === true) return model ? 'enabled' : 'unconfigured'
  return ''
}

/** 宽容归一：新契约字段逐项读取；旧服务端只有 enabled 时按「有模型=正常」推导。 */
function normalize(raw: unknown, defaults?: RerankStatus | null): RerankStatus {
  const rec = raw && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : {}
  const enabled = typeof rec.enabled === 'boolean'
    ? rec.enabled
    : defaults?.enabled ?? null
  const model = text(rec.model) || defaults?.model || ''
  const rawState = text(rec.state)
  const state = STATE_VALUES.includes(rawState as RerankStateValue)
    ? (rawState as RerankStateValue)
    : deriveState(enabled, model) || defaults?.state || ''
  const rawCooldown = rec.cooldown_seconds
  const cooldownSeconds = typeof rawCooldown === 'number' && Number.isFinite(rawCooldown) && rawCooldown >= 0
    ? rawCooldown
    : defaults?.cooldownSeconds ?? null
  return {
    enabled,
    model,
    state,
    protocol: text(rec.protocol) || defaults?.protocol || '',
    reason: text(rec.reason) || defaults?.reason || '',
    error: parseError(rec.error) ?? defaults?.error ?? null,
    retryAt: text(rec.retry_at) || defaults?.retryAt || '',
    cooldownSeconds,
    available: typeof rec.available === 'boolean' ? rec.available : defaults?.available ?? true,
  }
}

const fallback = computed<RerankStatus | null>(() => {
  if (!props.availability) return null
  const status = normalize(props.availability, null)
  // availability 段没有 enabled 字段；有 state 时按 state 反推开关位置。
  if (status.enabled === null && status.state) status.enabled = status.state !== 'off'
  return status
})

const status = computed<RerankStatus | null>(() => fetched.value ?? fallback.value)

const stateLabel = computed(() => (status.value?.state ? STATE_LABELS[status.value.state] : '状态未知'))
const stateTone = computed(() => (status.value?.state ? STATE_TONES[status.value.state] : 'muted'))
const reasonText = computed(() => {
  const reason = status.value?.reason ?? ''
  return reason ? REASON_TEXT[reason] ?? reason : ''
})
const modelText = computed(() => status.value?.model || props.binding || '未绑定')
const protocolText = computed(() => status.value?.protocol || '未配置')
const errorText = computed(() => {
  const error = status.value?.error
  if (!error) return ''
  const message = error.message || '上游返回错误'
  return error.code ? `${message}（${error.code}）` : message
})
const errorTime = computed(() => formatHealthTime(status.value?.error?.at))

function durationText(seconds: number | null): string {
  if (seconds === null || seconds <= 0) return ''
  if (seconds < 60) return `${Math.ceil(seconds)} 秒`
  if (seconds < 3600) return `${Math.ceil(seconds / 60)} 分钟`
  return `${(seconds / 3600).toFixed(1)} 小时`
}

const retryText = computed(() => {
  const at = formatHealthTime(status.value?.retryAt)
  const span = durationText(status.value?.cooldownSeconds ?? null)
  if (at && span) return `预计 ${at} 恢复（约 ${span} 后）`
  if (at) return `预计 ${at} 恢复`
  if (span) return `预计约 ${span} 后恢复`
  return ''
})

const description = computed(() => {
  const current = status.value
  if (!current) return ''
  switch (current.state) {
    case 'enabled':
      return current.model
        ? `重排服务正常工作：检索结果会先交给 ${current.model} 重新排序。`
        : '重排服务正常工作：检索结果会先经过专用重排服务重新排序。'
    case 'cooldown':
      return `${reasonText.value || '重排服务暂时不可用'}；冷却期间检索按普通排序，不会报错。`
    case 'failed_last':
      return `${reasonText.value ? `${reasonText.value}；` : ''}上一次重排调用没有成功${errorText.value ? `：${errorText.value}` : ''}。下次检索会重新尝试；仍然失败时按普通排序，不影响使用。`
    case 'unconfigured':
      return `${reasonText.value || '重排服务尚未配置'}。配置好之前检索按普通排序，不会报错。`
    case 'off':
      return '重排已关闭：检索按普通排序，不会报错。'
    default:
      return '暂时读不到重排状态；检索仍可用，失败时按普通排序。'
  }
})

function errorTextOf(value: unknown): string {
  return value instanceof Error ? value.message : String(value)
}

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    fetched.value = normalize(await apiRequest<unknown>('GET', 'config/rerank'), null)
  } catch (error) {
    fetched.value = null
    loadError.value = errorTextOf(error)
  } finally {
    loading.value = false
  }
}

async function toggle(): Promise<void> {
  const current = status.value
  if (busy.value || !current || current.enabled === null) return
  busy.value = true
  actionError.value = ''
  try {
    const data = await apiRequest<unknown>('PUT', 'config/rerank', { enabled: !current.enabled })
    fetched.value = normalize(data, current)
  } catch (error) {
    actionError.value = errorTextOf(error)
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  void load()
})
watch(() => props.refreshKey, () => {
  void load()
})
</script>

<template>
  <section class="mm-card rerank-card" data-testid="rerank-status-card">
    <header class="rr-head">
      <div class="rr-heading">
        <span class="rr-glyph" aria-hidden="true">⇅</span>
        <div class="rr-heading-copy">
          <div class="rr-title">
            重排服务
            <span class="rr-state" :data-tone="stateTone" data-testid="rerank-state-label">
              {{ stateLabel }}
            </span>
            <span v-if="status && !status.available && status.state !== 'off'" class="rr-unavailable">服务不可用</span>
          </div>
          <div class="rr-sub">检索结果交给专用重排服务重新排序；没配或关闭时按普通排序，不报错。</div>
        </div>
      </div>
      <label class="rr-switch" :class="{ 'is-busy': busy }">
        <input
          type="checkbox"
          role="switch"
          data-testid="rerank-enabled-toggle"
          :checked="status?.enabled === true"
          :disabled="loading || busy || !status || status.enabled === null"
          @change="toggle"
        />
        <span class="rr-track" aria-hidden="true"><span class="rr-knob"></span></span>
        <span class="rr-switch-text">
          {{ status?.enabled === true ? '已启用' : status?.enabled === false ? '已关闭' : '状态未知' }}
        </span>
      </label>
    </header>

    <div v-if="loading" class="rr-hint">正在读取重排状态…</div>
    <template v-else>
      <div v-if="loadError && !status" class="mm-banner mm-banner--err" role="alert" data-testid="rerank-load-error">
        读取重排状态失败：{{ loadError }}
        <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="load">重试</button>
      </div>

      <template v-if="status">
        <div class="rr-grid">
          <div class="rr-item">
            <span class="rr-k">当前模型</span>
            <span class="rr-v mono" data-testid="rerank-model">{{ modelText }}</span>
          </div>
          <div class="rr-item">
            <span class="rr-k">协议</span>
            <span class="rr-v mono" data-testid="rerank-protocol">{{ protocolText }}</span>
          </div>
        </div>

        <p class="rr-desc" data-testid="rerank-state-desc">{{ description }}</p>

        <div v-if="retryText" class="rr-retry" data-testid="rerank-retry">
          <span class="rr-retry-dot" aria-hidden="true"></span>{{ retryText }}
        </div>

        <div v-if="status.error" class="rr-error" data-testid="rerank-error">
          <span>原因：{{ errorText }}</span>
          <span v-if="errorTime" class="rr-error-time">记录于 {{ errorTime }}</span>
        </div>

        <div v-if="!status.available" class="rr-note">
          重排当前不可用（原因见上）；这不影响普通检索。
        </div>
        <div
          v-if="showRechoose !== false && (status.reason === 'unbound' || status.reason === 'wrong_category')"
          class="rr-actions"
        >
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" data-testid="rerank-rechoose" @click="emit('rechoose')">
            重新选择重排模型
          </button>
        </div>

        <div v-if="loadError" class="rr-note">
          状态刷新失败（{{ loadError }}）；下面显示的是上一次读取到的信息。
        </div>
        <div v-if="actionError" class="mm-banner mm-banner--err" role="alert" data-testid="rerank-action-error">
          切换失败：{{ actionError }}
        </div>
      </template>
    </template>
  </section>
</template>

<style scoped>
.rerank-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 13px 16px;
  border-color: var(--border-dim);
  background: var(--bg-2);
}
.rr-head {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 10px 14px;
}
.rr-heading {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  flex: 1 1 260px;
  min-width: 0;
}
.rr-glyph {
  width: 30px;
  height: 30px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 10px;
  background: var(--chip-accent-bg);
  color: var(--accent);
  font-size: 15px;
}
.rr-heading-copy {
  min-width: 0;
}
.rr-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
  color: var(--text-hi);
  font-size: 13.5px;
  font-weight: 700;
}
.rr-sub {
  margin-top: 2px;
  color: var(--text-dim);
  font-size: 11.5px;
  line-height: 1.6;
}
.rr-state {
  padding: 1px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
}
.rr-state[data-tone='ok'] { background: var(--badge-ok-bg); color: var(--success); }
.rr-state[data-tone='warn'] { background: var(--conflict-bg); color: var(--warn); }
.rr-state[data-tone='danger'] { background: var(--cc-wash); color: var(--danger); }
.rr-state[data-tone='muted'] { background: var(--tag-bg); color: var(--text-dim); }
.rr-unavailable {
  color: var(--warn);
  font-size: 11px;
  font-weight: 500;
}
.rr-switch {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex: none;
  cursor: pointer;
  user-select: none;
}
.rr-switch input {
  position: absolute;
  width: 1px;
  height: 1px;
  margin: -1px;
  padding: 0;
  border: 0;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}
.rr-track {
  position: relative;
  width: 38px;
  height: 21px;
  border-radius: 999px;
  background: var(--border);
  transition: background var(--dur-fast);
}
.rr-knob {
  position: absolute;
  top: 3px;
  left: 3px;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  background: var(--bg-1);
  box-shadow: 0 1px 3px var(--chip-accent-bg);
  transition: transform var(--dur-fast);
}
.rr-switch input:checked + .rr-track { background: var(--accent); }
.rr-switch input:checked + .rr-track .rr-knob { transform: translateX(17px); }
.rr-switch input:focus-visible + .rr-track { outline: 2px solid var(--focus-outline); outline-offset: 2px; }
.rr-switch input:disabled + .rr-track { opacity: .5; }
.rr-switch.is-busy { cursor: progress; }
.rr-switch-text {
  color: var(--text);
  font-size: 12px;
  white-space: nowrap;
}
.rr-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 6px 16px;
  padding: 8px 10px;
  border: 1px solid var(--border-dim);
  border-radius: var(--radius-md);
  background: var(--card-bg);
}
.rr-item {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}
.rr-k {
  flex: none;
  color: var(--text-dim);
  font-size: 11px;
}
.rr-v {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-hi);
  font-size: 12px;
}
.rr-desc {
  margin: 0;
  color: var(--text);
  font-size: 12.5px;
  line-height: 1.7;
}
.rr-retry {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--warn);
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}
.rr-retry-dot {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: var(--warn);
}
.rr-error {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  padding: 7px 10px;
  border: 1px solid var(--danger);
  border-radius: var(--radius-sm);
  background: var(--cc-wash);
  color: var(--danger);
  font-size: 11.5px;
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.rr-error-time {
  color: var(--text-dim);
}
.rr-note {
  color: var(--text-dim);
  font-size: 11px;
  line-height: 1.6;
}
.rr-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
@media (max-width: 720px) {
  .rr-head { flex-direction: column; align-items: stretch; }
  .rr-switch { align-self: flex-start; }
}
</style>
