/**
 * api/normalize ——后端响应形态归一（只取移动端最小必需字段）。
 *
 * GET /history/{sid}：裸数组（真实后端）或 {messages:[...]} 信封同吃；
 * GET /history：全局时间线信封 {messages:[...]}（新→旧）同吃。
 * 消息只保留 user/assistant 且有 event_id 的条目（event_id 是去重/合并键）。
 */

export interface WireMessage {
  eventId: string
  ts: string
  role: 'user' | 'assistant'
  content: string
  clientMessageId?: string
  /** 未完成回复标记：仅 assistant 消息可能为 true，键缺省即 false。 */
  incomplete?: boolean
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
    out.push(message)
  }
  return out
}
