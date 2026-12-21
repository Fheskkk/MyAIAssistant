/**
 * api/intentions ——「安排」只读页的接口层（只有 GET /intentions/overview）。
 *
 * AI 在对话里创建/修改的待办、日程与目标由服务端按固定口径分成今天 / 接下来 /
 * 已完成三区；客户端只读消费，不新建、不编辑、不完成、不取消、不删除。
 * 错误走 api/client 的 ApiError，由视图显示失败态并允许重试。
 *
 * 响应结构显式校验：顶层不是对象、缺少 sections、某个分区不是数组或条目缺少 id
 * 时抛错（视图显示失败态，不把异常响应伪装成「没有安排」）；totals / truncated /
 * limit 等辅助字段缺失时按分区条数与请求值降级。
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
const SECTION_LABELS: Record<IntentionSectionKey, string> = {
  today: '今天',
  upcoming: '接下来',
  done: '已完成',
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function textField(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

function numberField(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function invalidResponse(reason: string): never {
  throw new Error(`安排数据格式异常：${reason}`)
}

function normalizeItem(value: unknown): IntentionItem {
  if (!isRecord(value)) invalidResponse('条目不是对象')
  const id = typeof value.id === 'string' ? value.id : ''
  if (!id) invalidResponse('条目缺少 id')
  const status: IntentionStatus = value.status === 'done' || value.status === 'cancelled'
    ? value.status
    : 'open'
  return {
    id,
    title: typeof value.title === 'string' ? value.title : '',
    status,
    horizon: typeof value.horizon === 'string' ? value.horizon : '',
    due_at: textField(value.due_at),
    due_text: textField(value.due_text),
    recur: textField(value.recur),
    exec_mode: textField(value.exec_mode),
    fired: value.fired === true,
    parent_id: textField(value.parent_id),
    created_ts: typeof value.created_ts === 'string' ? value.created_ts : '',
  }
}

function normalizeOverview(raw: unknown, fallbackLimit: number): IntentionOverview {
  if (!isRecord(raw)) invalidResponse('响应不是对象')
  if (!isRecord(raw.sections)) invalidResponse('响应缺少 sections')
  const rawSections = raw.sections
  const rawTotals = isRecord(raw.totals) ? raw.totals : {}
  const rawTruncated = isRecord(raw.truncated) ? raw.truncated : {}
  const sections = {} as Record<IntentionSectionKey, IntentionItem[]>
  const totals = {} as Record<IntentionSectionKey, number>
  const truncated = {} as Record<IntentionSectionKey, boolean>
  for (const key of SECTION_KEYS) {
    const value = rawSections[key]
    if (!Array.isArray(value)) invalidResponse(`「${SECTION_LABELS[key]}」分区不是数组`)
    const list = value.map(normalizeItem)
    sections[key] = list
    totals[key] = numberField(rawTotals[key]) ?? list.length
    truncated[key] = rawTruncated[key] === true
  }
  const limit = numberField(raw.limit)
  return {
    generated_at: typeof raw.generated_at === 'string' ? raw.generated_at : '',
    timezone: typeof raw.timezone === 'string' ? raw.timezone : '',
    today: typeof raw.today === 'string' ? raw.today : '',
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
