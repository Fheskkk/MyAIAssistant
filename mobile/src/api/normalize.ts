/**
 * api/normalize ——后端响应形态归一（只取移动端最小必需字段）。
 *
 * GET /history：统一信封 {messages:[...]}（新→旧）；全局时间线快照由调用方按游标读取。
 * 归一层仍容忍裸数组（旧服务端/测试桩），生产路径不再产生该形状。
 * 消息只保留 user/assistant 且有 event_id 的条目（event_id 是去重/合并键）；
 * 另识别 role="system" 且带合法 intention_notice 的安排通知卡片条目（来自已落账
 * 的 intention_created / intention_cancelled 事件，与消息同一时间线按序渲染）。
 * assets / asset_kind 条件透传：有附件才有键（图片消息 asset_kind="image"，
 * 语音消息只有 assets）。
 */
import { parseIntentionNotice } from '../core/intentionNotice'
import type { IntentionNoticeEvent } from '../ws/stream'

export interface WireMessage {
  eventId: string
  ts: string
  role: 'user' | 'assistant' | 'system'
  content: string
  clientMessageId?: string
  /** 未完成回复标记：仅 assistant 消息可能为 true，键缺省即 false。 */
  incomplete?: boolean
  /** 附件资产引用（ast_ 前缀）：图片或语音消息，零附件即无此键。 */
  assets?: string[]
  /** 附件种类：后端给出 "image" 时按图片渲染，否则按语音条。 */
  assetKind?: string
  /** 安排变更通知卡片（历史条目）：存在时按卡片渲染，无普通气泡。 */
  intentionNotice?: IntentionNoticeEvent
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function toList(data: unknown, key: string): unknown[] {
  if (Array.isArray(data)) return data
  if (isRecord(data) && Array.isArray(data[key])) return data[key] as unknown[]
  return []
}

export function normalizeHistory(data: unknown): WireMessage[] {
  const out: WireMessage[] = []
  for (const raw of toList(data, 'messages')) {
    if (!isRecord(raw)) continue
    const eventId = typeof raw.event_id === 'string' ? raw.event_id : ''
    if (!eventId) continue
    if (raw.role === 'system') {
      // 安排通知卡片条目：旧服务端没有、畸形条目忽略（不当成普通消息）
      const notice = parseIntentionNotice(raw.intention_notice)
      if (!notice) continue
      out.push({
        eventId,
        ts: typeof raw.ts === 'string' ? raw.ts : '',
        role: 'system',
        content: '',
        intentionNotice: notice,
      })
      continue
    }
    const role = raw.role === 'assistant' ? 'assistant' : raw.role === 'user' ? 'user' : ''
    if (!role) continue
    const message: WireMessage = {
      eventId,
      ts: typeof raw.ts === 'string' ? raw.ts : '',
      role,
      content: typeof raw.content === 'string' ? raw.content : '',
    }
    if (typeof raw.client_message_id === 'string' && raw.client_message_id) {
      message.clientMessageId = raw.client_message_id
    }
    if (raw.incomplete === true) {
      message.incomplete = true
    }
    if (Array.isArray(raw.assets)) {
      const assets = raw.assets.filter(
        (item): item is string => typeof item === 'string' && item.length > 0,
      )
      if (assets.length) message.assets = assets
    }
    if (typeof raw.asset_kind === 'string' && raw.asset_kind) {
      message.assetKind = raw.asset_kind
    }
    out.push(message)
  }
  return out
}
