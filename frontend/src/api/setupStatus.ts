/**
 * api/setupStatus ——「模型未配置」状态契约（GET /config/setup-status）。
 *
 * 服务端应答（schema_version=1）：
 * - ready: true / false / null（null = 未知，按旧服务端兼容处理，不阻塞）；
 * - summary、required_missing（如 ["chat","embedding"]）、checked_at；
 * - missing：未就绪项，每项 {role,label,required,optional,state,code,reason,provider,model,fix}；
 * - items：按角色分组的 chat/embedding/rerank/vision；
 * - config：不含密钥，但可能含角色线索——本层刻意不保留该字段，
 *   界面没有任何可展示的密钥线索（config 原样丢弃）。
 *
 * 只做宽容解析：形状不认 → null（未知），调用方据此降级不阻塞聊天。
 */
import type { ApiError } from './client'

export interface SetupStatusItem {
  role: string
  label: string
  required: boolean
  optional: boolean
  state: string
  code: string
  reason: string
  provider: string
  model: string
  fix: string
}

export interface SetupStatus {
  schemaVersion: 1
  ready: boolean | null
  summary: string
  requiredMissing: string[]
  missing: SetupStatusItem[]
  items: Record<string, SetupStatusItem>
  checkedAt: string
}

/** 契约角色 → 界面称谓（服务端 label 缺失时兜底）。 */
export const SETUP_ROLE_LABELS: Record<string, string> = {
  chat: '对话模型',
  embedding: '向量模型',
  rerank: '重排模型',
  vision: '识图模型',
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function parseItem(raw: unknown): SetupStatusItem | null {
  if (!isRecord(raw)) return null
  const role = text(raw.role)
  if (!role) return null
  return {
    role,
    label: text(raw.label) || SETUP_ROLE_LABELS[role] || role,
    required: raw.required !== false,
    optional: raw.optional === true,
    state: text(raw.state),
    code: text(raw.code),
    reason: text(raw.reason),
    provider: text(raw.provider),
    model: text(raw.model),
    fix: text(raw.fix),
  }
}

export function parseSetupStatus(payload: unknown): SetupStatus | null {
  if (!isRecord(payload) || payload.schema_version !== 1) return null
  const ready = payload.ready === true ? true : payload.ready === false ? false : null
  const requiredMissing = Array.isArray(payload.required_missing)
    ? payload.required_missing.map(text).filter((role) => role.length > 0)
    : []
  const missing: SetupStatusItem[] = []
  if (Array.isArray(payload.missing)) {
    for (const raw of payload.missing) {
      const item = parseItem(raw)
      if (item) missing.push(item)
    }
  }
  const items: Record<string, SetupStatusItem> = {}
  if (isRecord(payload.items)) {
    for (const [key, raw] of Object.entries(payload.items)) {
      const item = parseItem(raw)
      if (item) items[key] = item
    }
  }
  return {
    schemaVersion: 1,
    ready,
    summary: text(payload.summary),
    requiredMissing,
    missing,
    items,
    checkedAt: text(payload.checked_at),
  }
}

/** 未就绪角色集合：required_missing 与 missing 取并集（两者任一出现都算缺）。 */
export function missingRoles(status: SetupStatus | null): string[] {
  if (!status || status.ready !== false) return []
  const roles = new Set(status.requiredMissing)
  for (const item of status.missing) roles.add(item.role)
  return [...roles]
}

/** 缺对话模型（唯一会拦住发送的角色；向量/重排/识图不拦发送）。 */
export function isChatModelMissing(status: SetupStatus | null): boolean {
  if (!status || status.ready !== false) return false
  return status.requiredMissing.includes('chat') || status.missing.some((item) => item.role === 'chat')
}

/** POST /chat 的 503 model_not_configured 识别（兼容 ApiError 与替身错误）。 */
export function isModelNotConfiguredError(error: unknown): boolean {
  if (!isRecord(error)) return false
  const candidate = error as Partial<ApiError> & { status?: unknown; body?: unknown; message?: unknown }
  if (candidate.status !== 503) return false
  const body = isRecord(candidate.body) ? candidate.body : null
  if (body && body.error === 'model_not_configured') return true
  return typeof candidate.message === 'string' && candidate.message.includes('model_not_configured')
}

/** 503 model_not_configured 的具体原因（错误体 reason 优先，其次 detail；缺席 = 空串）。 */
export function modelNotConfiguredReason(error: unknown): string {
  if (!isRecord(error)) return ''
  const body = isRecord(error.body) ? error.body : null
  if (!body) return ''
  for (const key of ['reason', 'detail']) {
    const value = body[key]
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return ''
}

/** 缺对话模型时的统一文案（发送被拦与 503 回落共用）。 */
export const MODEL_NOT_CONFIGURED_TEXT = '还没有配置对话模型，这条消息没有发出。请先在设置中配置对话模型。'
