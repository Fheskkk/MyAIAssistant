/**
 * core/intentionNotice ——安排变更通知卡片的展示文案（intention_notice 帧）。
 *
 * 服务端在 AI 添加/取消安排落账后广播 intention_notice 帧（action ∈ created/cancelled，
 * 带 intention_id / title / horizon，可选 due_at / recur / reason）。卡片只是展示提示：
 * 服务端事件流与「安排」页才是权威状态。
 */
import type { IntentionNoticeEvent } from '../ws/stream'

/** 解析服务端 snake_case 的通知载荷（WS 帧顶层 / 历史条目 intention_notice 对象共用）。
 * 只认 created/cancelled 且带 intention_id；缺 horizon 时保留空串（由展示层兜底）。 */
export function parseIntentionNotice(raw: unknown): IntentionNoticeEvent | null {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return null
  const data = raw as Record<string, unknown>
  const action = data.action === 'created' || data.action === 'cancelled' ? data.action : null
  const intentionId = typeof data.intention_id === 'string' ? data.intention_id : ''
  if (!action || !intentionId) return null
  const notice: IntentionNoticeEvent = {
    action,
    intentionId,
    title: typeof data.title === 'string' ? data.title : '',
    horizon: typeof data.horizon === 'string' ? data.horizon : '',
  }
  if (typeof data.due_at === 'string' && data.due_at) notice.dueAt = data.due_at
  if (typeof data.recur === 'string' && data.recur) notice.recur = data.recur
  if (typeof data.reason === 'string' && data.reason) notice.reason = data.reason
  if (typeof data.event_id === 'string' && data.event_id) notice.eventId = data.event_id
  if (typeof data.ts === 'string' && data.ts) notice.ts = data.ts
  return notice
}

const HORIZON_LABELS: Record<string, string> = {
  today: '今日',
  week: '本周',
  month: '本月目标',
  year: '今年目标',
}

/** 卡片标题：「已添加安排」/「已取消安排」。 */
export function intentionNoticeHeading(action: IntentionNoticeEvent['action']): string {
  return action === 'created' ? '已添加安排' : '已取消安排'
}

/** 时间尺度徽标文案（与安排页同口径）；未知取值原样显示。 */
export function intentionNoticeHorizon(horizon: string): string {
  return HORIZON_LABELS[horizon] ?? (horizon || '安排')
}

/** 「截止 2026-12-28 18:00」：按 ISO 串字面取日期时刻（与安排页同口径，不做时区换算）。 */
export function intentionNoticeDue(dueAt: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(dueAt ?? '')
  if (!match) return ''
  return `截止 ${match[1]}-${match[2]}-${match[3]} ${match[4]}:${match[5]}`
}

/** 卡片的附加信息行：添加时是截止时间/重复标记，取消时是原因；无内容 = ''。 */
export function intentionNoticeMeta(notice: IntentionNoticeEvent): string {
  if (notice.action === 'cancelled') {
    const reason = (notice.reason ?? '').trim()
    return reason ? `原因：${reason}` : ''
  }
  const parts: string[] = []
  if (notice.dueAt) {
    const due = intentionNoticeDue(notice.dueAt)
    if (due) parts.push(due)
  }
  if (notice.recur) parts.push('重复')
  return parts.join(' · ')
}
