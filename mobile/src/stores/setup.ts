/**
 * stores/setup ——服务端模型配置状态（只读提示；安卓没有模型配置入口）。
 *
 * 数据面：GET /config/setup-status（schema_version=1，不含密钥）。这里只做三件事：
 * - ready=false 且缺对话模型 → 禁用发送 + 对话页顶部醒目提示（指路电脑端）；
 * - 只缺向量模型 → 聊天照常，仅提示「记忆/知识库暂不可用」，不误报聊天不可用；
 * - optional=true 的缺项 → 次级样式列出，不阻塞。
 *
 * 兼容口径：ready=null、接口失败、旧服务端（404/无此端点）一律不阻塞聊天，
 * 只给弱提示「状态不可用」。POST /chat 返回 503 model_not_configured 时以真实
 * 错误为准先按缺对话模型处理（不自动重试、不重复插入用户消息）；之后重新拉状态，
 * ready=true 立即收起，无需重启 App。
 */
import { computed, reactive } from 'vue'

import { getSetupStatus } from '../api/client'
import type { SetupStatusPayload } from '../api/client'
import { settings } from './settings'

export interface SetupMissingItem {
  role: string
  label: string
  /** 服务端标记为必需（缺了就影响功能）。 */
  required: boolean
  /** 服务端标记为可选：只做次级提示，不阻塞。 */
  optional: boolean
  state: string
  code: string
  reason: string
  provider: string
  model: string
  /** 服务端给的修复指引（安卓只展示「去电脑端配置」，不渲染具体操作）。 */
  fix: string
}

export type SetupTone = 'block' | 'warn' | 'muted'

/** 对话页顶部提示：block=醒目且禁用发送；warn=醒目但不阻塞；muted=弱提示。 */
export interface SetupNotice {
  tone: SetupTone
  title: string
  lines: string[]
  /** optional 缺项名称（默认折叠，点击摘要才展开）。 */
  optionalLabels: string[]
  /** 紧凑摘要，例如「另有 2 项可选能力未配置（重排、识图）」。 */
  optionalSummary: string
}

export interface SetupState {
  /** unknown=还没查；ready=齐全；missing=缺项；unavailable=查不到/旧服务端。 */
  status: 'unknown' | 'ready' | 'missing' | 'unavailable'
  /** 服务端原样语义：true/false/null（null=未知，按旧服务端兼容）。 */
  ready: boolean | null
  summary: string
  missing: SetupMissingItem[]
  /** 服务端 required_missing（缺项 fallback 时由 missing 里的 required 项推导）。 */
  requiredMissing: string[]
  checkedAt: string
  loading: boolean
  /** 503 model_not_configured 兜底：状态接口还没回来也先按缺对话模型处理。 */
  chatBlockedByError: boolean
}

export const setup = reactive<SetupState>({
  status: 'unknown',
  ready: null,
  summary: '',
  missing: [],
  requiredMissing: [],
  checkedAt: '',
  loading: false,
  chatBlockedByError: false,
})

/** 缺项状态里视为「没配好」的值（用于 items fallback；missing 字段优先）。 */
const ABSENT_STATES = new Set([
  'missing',
  'unconfigured',
  'not_configured',
  'absent',
  'invalid',
  'error',
])

const POLL_MS = 20000

function text(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

/** 缺项数组归一化：容忍字段缺失/类型不对（旧服务端或中间版本）。 */
export function normalizeSetupMissing(raw: unknown): SetupMissingItem[] {
  const list = Array.isArray(raw) ? raw : []
  const out: SetupMissingItem[] = []
  for (const item of list) {
    if (!item || typeof item !== 'object') continue
    const row = item as Record<string, unknown>
    const role = text(row.role)
    const label = text(row.label) || role
    if (!role && !label) continue
    out.push({
      role: role || label,
      label: label || role,
      required: row.required === true,
      optional: row.optional === true,
      state: text(row.state),
      code: text(row.code),
      reason: text(row.reason),
      provider: text(row.provider),
      model: text(row.model),
      fix: text(row.fix),
    })
  }
  return out
}

function normalizeRoles(raw: unknown): string[] {
  const list = Array.isArray(raw) ? raw : []
  const out: string[] = []
  for (const item of list) {
    if (typeof item !== 'string' || !item) continue
    if (!out.includes(item)) out.push(item)
  }
  return out
}

/** 必需缺项：服务端 required_missing ∪ missing 里 required 且非 optional 的项。 */
export const requiredRoles = computed<Set<string>>(() => {
  const roles = new Set(setup.requiredMissing)
  for (const item of setup.missing) {
    if (item.required && !item.optional) roles.add(item.role)
  }
  return roles
})

/** 缺对话模型：禁用发送（503 兜底同样算）。 */
export const chatSendBlocked = computed(() =>
  setup.chatBlockedByError || (setup.status === 'missing' && requiredRoles.value.has('chat')),
)

/** 缺向量模型：聊天可用，只提示记忆/知识库暂不可用。 */
export const embeddingUnavailable = computed(
  () => setup.status === 'missing' && requiredRoles.value.has('embedding'),
)

function joinChinese(parts: string[]): string {
  if (parts.length <= 1) return parts[0] ?? ''
  if (parts.length === 2) return `${parts[0]}和${parts[1]}`
  return `${parts.slice(0, -1).join('、')}和${parts[parts.length - 1]}`
}

const ROLE_LABEL: Record<string, string> = { chat: '对话模型', embedding: '向量模型' }

function requiredLabels(): string[] {
  const labels: string[] = []
  const roles = requiredRoles.value
  for (const role of ['chat', 'embedding']) {
    if (roles.has(role)) labels.push(ROLE_LABEL[role])
  }
  for (const item of setup.missing) {
    if (!item.required || item.optional) continue
    if (item.role === 'chat' || item.role === 'embedding') continue
    labels.push(item.label || item.role)
  }
  return labels
}

/** 可选缺项收成一条摘要，避免首次启动同屏堆到四行。 */
function optionalSummary(labels: string[]): string {
  if (!labels.length) return ''
  return `另有 ${labels.length} 项可选能力未配置（${labels.join('、')}）`
}

/** 对话页顶部提示（null = 不显示）。 */
export const setupNotice = computed<SetupNotice | null>(() => {
  const optionalLabels = setup.missing
    .filter((item) => item.optional)
    .map((item) => item.label)
  const optional = optionalSummary(optionalLabels)

  const blocked = chatSendBlocked.value
  const labels = requiredLabels()

  if (blocked) {
    const parts = labels.length ? labels : ['对话模型']
    // 只给一个结论：缺对话模型 = 无法发送。不再叠加“聊天仍可正常使用”这类相反口径，
    // 即使同时缺向量模型也一样（向量缺项只体现在标题的缺项列表里）。
    return {
      tone: 'block',
      title: `服务端还缺${joinChinese(parts)}，请在电脑端配置`,
      lines: ['暂时无法发送消息；在电脑端配好对话模型后会自动恢复，不需要重启 App。'],
      optionalLabels,
      optionalSummary: optional,
    }
  }

  if (setup.status === 'missing' && labels.length) {
    const lines: string[] = []
    if (requiredRoles.value.has('embedding')) {
      lines.push('聊天仍可正常使用；记忆/知识库暂不可用。')
    }
    for (const item of requiredOthers()) {
      lines.push(`${item.label}相关功能暂不可用。`)
    }
    return {
      tone: 'warn',
      title: `服务端还缺${joinChinese(labels)}，请在电脑端配置`,
      lines,
      optionalLabels,
      optionalSummary: optional,
    }
  }

  if (setup.status === 'missing' && optional) {
    // ready=false 但没有必需缺项：只留一条可选摘要（名称已在摘要里），不阻塞、不占多行
    return {
      tone: 'muted',
      title: optional,
      lines: [],
      optionalLabels: [],
      optionalSummary: '',
    }
  }

  // ready=false 但没有任何缺项明细：没有可操作信息，不提示。
  // 旧服务端（404）/ready=null 的 'unavailable' 同样静默：能正常聊天，用户无可操作项。
  return null
})

/** 除 chat/embedding 之外的必需缺项（按服务端 label 展示）。 */
function requiredOthers(): SetupMissingItem[] {
  return setup.missing.filter(
    (item) => item.required && !item.optional
      && item.role !== 'chat' && item.role !== 'embedding',
  )
}

let inflight: Promise<void> | null = null
let generation = 0
let pollTimer: ReturnType<typeof setTimeout> | null = null

function stopPolling(): void {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

/** 缺项期间低频复查：电脑端配好之后不必重启 App，ready=true 立即收起。 */
function schedulePolling(): void {
  stopPolling()
  if (!settings.serverBase) return
  const blocked = setup.status === 'missing' || setup.chatBlockedByError
  if (!blocked) return
  pollTimer = setTimeout(() => {
    pollTimer = null
    void refreshSetupStatus()
  }, POLL_MS)
}

function applyPayload(payload: SetupStatusPayload | null, failed: boolean): void {
  if (failed || !payload) {
    // 接口失败/旧服务端：不阻塞聊天，只给弱提示
    setup.status = 'unavailable'
    setup.ready = null
    setup.summary = ''
    setup.missing = []
    setup.requiredMissing = []
    setup.checkedAt = ''
    setup.chatBlockedByError = false
    return
  }

  const ready = payload.ready === true ? true : payload.ready === false ? false : null
  const fromMissing = normalizeSetupMissing(payload.missing)
  const missing = fromMissing.length
    ? fromMissing
    : normalizeSetupMissing(payload.items).filter((item) => ABSENT_STATES.has(item.state.toLowerCase()))
  const requiredMissing = normalizeRoles(payload.required_missing)

  setup.summary = text(payload.summary)
  setup.checkedAt = text(payload.checked_at)

  if (ready === null) {
    // 未知：不显示阻塞提示、不禁用聊天（503 兜底标记保留）
    setup.status = 'unavailable'
    setup.ready = null
    setup.missing = []
    setup.requiredMissing = []
    return
  }

  setup.ready = ready
  setup.missing = missing
  setup.requiredMissing = requiredMissing
  setup.status = ready ? 'ready' : 'missing'
  // ready=true 立即解除 503 兜底：配置好后提示立即收起
  if (ready) setup.chatBlockedByError = false
}

/** 拉取模型配置状态（启动/回前台/重连/503 后调用；并发去重）。 */
export function refreshSetupStatus(): Promise<void> {
  if (!settings.serverBase) return Promise.resolve()
  if (inflight) return inflight
  const requestGeneration = generation
  const base = settings.serverBase
  setup.loading = true
  inflight = (async () => {
    try {
      const payload = await getSetupStatus()
      if (requestGeneration !== generation || base !== settings.serverBase) return
      applyPayload(payload, false)
    } catch {
      if (requestGeneration !== generation || base !== settings.serverBase) return
      applyPayload(null, true)
    } finally {
      if (requestGeneration === generation) {
        setup.loading = false
        inflight = null
        schedulePolling()
      }
    }
  })()
  return inflight
}

/** POST /chat 503 model_not_configured：先按缺对话模型展示，不自动重试；
 *  只有之后重新拉到的状态（回前台/重连/兜底轮询）明确 ready=true 才收起。 */
export function noteChatModelMissing(): void {
  setup.chatBlockedByError = true
  schedulePolling()
}

/** 切换服务器/重新装配时清空（未知态不阻塞）。 */
export function resetSetup(): void {
  generation += 1
  inflight = null
  stopPolling()
  setup.status = 'unknown'
  setup.ready = null
  setup.summary = ''
  setup.missing = []
  setup.requiredMissing = []
  setup.checkedAt = ''
  setup.loading = false
  setup.chatBlockedByError = false
}
