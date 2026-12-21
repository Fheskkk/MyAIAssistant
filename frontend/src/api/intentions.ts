/**
 * api/intentions ——「安排」只读页的接口层（只有 GET /intentions/overview）。
 *
 * AI 在对话里创建/修改的待办、日程与目标由服务端按固定口径分成今天 / 接下来 /
 * 已完成三区；客户端只读消费，不新建、不编辑、不完成、不取消、不删除。
 * 错误走 api/client 的 ApiError，由视图显示失败态并允许重试。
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

/** 只读总览：GET /intentions/overview?limit=N。本模块不导出任何写接口。 */
export function getIntentionsOverview(
  limit = INTENTIONS_OVERVIEW_LIMIT,
): Promise<IntentionOverview> {
  return apiRequest<IntentionOverview>(
    'GET',
    `intentions/overview?limit=${encodeURIComponent(String(limit))}`,
  )
}
