/**
 * api/intentions —— 安卓端「安排」只读覆盖层的接口层（只有 GET /intentions/overview）。
 *
 * 服务端按固定口径分成「今天 / 接下来 / 已完成」三区，每区最多 limit 条（缺省 50、
 * 上限 200），超出用 truncated 标记；客户端只读消费，没有任何写接口。
 *
 * 请求走 api/client 的 apiRequest（Bearer 鉴权、超时与 ApiError 分级）。
 * 响应做字段归一：顶层或 sections 不是对象、已出现的分区不是数组时明确抛错
 * （视图进入失败态，不伪装成空数据）；缺分区按空数组、缺 totals 按本区条数、
 * 缺 limit 按请求值降级。
 */
import { apiRequest } from './client'

export type IntentionStatus = 'open' | 'done' | 'cancelled'
export type IntentionHorizon = 'today' | 'week' | 'month' | 'year'
export type IntentionSectionKey = 'today' | 'upcoming' | 'done'

export interface IntentionItem {
  /** `int_` 前缀意图 ID；界面不展示，只作列表键。 */
  id: string
  title: string
  status: IntentionStatus
  horizon: IntentionHorizon | string
  /** 归一后的 `+08:00` ISO 串；无截止为 null。 */
  due_at: string | null
  /** 自然语言时间（如「今天下班」）；没有则 null。 */
  due_text: string | null
  /** 重复规则原文；无则 null。 */
  recur: string | null
  /** `llm` = 到点由任务执行环产出内容；null/direct = 普通提醒。 */
  exec_mode: string | null
  /** 本次 occurrence 是否已触发过提醒（不是终态）。 */
  fired: boolean
  parent_id: string | null
  created_ts: string
}

export interface IntentionOverview {
  generated_at: string
  timezone: string
  /** 服务端按 Asia/Shanghai 算出的「今天」（YYYY-MM-DD）。 */
  today: string
  limit: number
  sections: Record<IntentionSectionKey, IntentionItem[]>
  totals: Record<IntentionSectionKey, number>
  truncated: Record<IntentionSectionKey, boolean>
}

/** 与服务端缺省一致的单区上限；超出由服务端用 truncated 标记。 */
export const INTENTIONS_OVERVIEW_LIMIT = 50

const SECTION_KEYS: IntentionSectionKey[] = ['today', 'upcoming', 'done']

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {}
}

function textField(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

function numberField(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function normalizeItem(value: unknown): IntentionItem | null {
  const row = asRecord(value)
  const id = typeof row.id === 'string' ? row.id : ''
  if (!id) return null
  const status: IntentionStatus = row.status === 'done' || row.status === 'cancelled'
    ? row.status
    : 'open'
  return {
    id,
    title: typeof row.title === 'string' ? row.title : '',
    status,
    horizon: typeof row.horizon === 'string' ? row.horizon : '',
    due_at: textField(row.due_at),
    due_text: textField(row.due_text),
    recur: textField(row.recur),
    exec_mode: textField(row.exec_mode),
    fired: row.fired === true,
    parent_id: textField(row.parent_id),
    created_ts: typeof row.created_ts === 'string' ? row.created_ts : '',
  }
}

function normalizeOverview(raw: unknown, fallbackLimit: number): IntentionOverview {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error('安排数据格式异常：响应不是对象')
  }
  const body = raw as Record<string, unknown>
  if (!body.sections || typeof body.sections !== 'object' || Array.isArray(body.sections)) {
    throw new Error('安排数据格式异常：缺少 sections')
  }
  const rawSections = body.sections as Record<string, unknown>
  for (const key of SECTION_KEYS) {
    if (key in rawSections && !Array.isArray(rawSections[key])) {
      throw new Error(`安排数据格式异常：${key} 不是数组`)
    }
  }
  const rawTotals = asRecord(body.totals)
  const rawTruncated = asRecord(body.truncated)
  const sections = {} as Record<IntentionSectionKey, IntentionItem[]>
  const totals = {} as Record<IntentionSectionKey, number>
  const truncated = {} as Record<IntentionSectionKey, boolean>
  for (const key of SECTION_KEYS) {
    const list = Array.isArray(rawSections[key])
      ? (rawSections[key] as unknown[])
        .map(normalizeItem)
        .filter((item): item is IntentionItem => item !== null)
      : []
    sections[key] = list
    totals[key] = numberField(rawTotals[key]) ?? list.length
    truncated[key] = rawTruncated[key] === true
  }
  const limit = numberField(body.limit)
  return {
    generated_at: typeof body.generated_at === 'string' ? body.generated_at : '',
    timezone: typeof body.timezone === 'string' ? body.timezone : '',
    today: typeof body.today === 'string' ? body.today : '',
    limit: limit !== null && limit > 0 ? limit : fallbackLimit,
    sections,
    totals,
    truncated,
  }
}

/** 只读总览：GET /intentions/overview?limit=N。本模块不导出任何写接口。 */
export async function getIntentionsOverview(
  limit = INTENTIONS_OVERVIEW_LIMIT,
): Promise<IntentionOverview> {
  const raw = await apiRequest<unknown>(
    'GET',
    `intentions/overview?limit=${encodeURIComponent(String(limit))}`,
  )
  return normalizeOverview(raw, limit)
}

/**
 * 任意请求错误 → 给用户看的一句说明（按 ApiError 的 kind/code 分级）：
 * - auth（401）：引导去设置更新令牌；
 * - server-config / network：保留 api/client 写好的说明（含服务地址）；
 * - http：优先服务端 detail，其次按 state_unreadable / invalid_limit 给下一步。
 * 没有可展示内容时返回空串，由视图只用统一失败文案兜底。
 */
export function intentionsFailureText(error: unknown): string {
  const record = asRecord(error)
  const kind = record.kind
  const code = typeof record.code === 'string' ? record.code : ''
  const message = typeof record.message === 'string' ? record.message.trim() : ''
  if (kind === 'auth') return '访问令牌无效或缺失，请到设置中更新令牌。'
  if (kind === 'server-config' || kind === 'network') return message
  const detail = typeof record.detail === 'string' ? record.detail.trim() : ''
  if (detail) return detail
  if (code === 'state_unreadable') return '服务端暂时读不到安排，请稍后重试。'
  if (code === 'invalid_limit') return '请求参数不合法，请更新客户端后再试。'
  return message
}
