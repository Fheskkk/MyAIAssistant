/**
 * core/merge ——转录渲染合并（服务端权威快照 + 本地待发 + 流式草稿）。
 *
 * 规则：
 * 1. 服务端消息按快照顺序（升序）展示，eventId 为键；
 * 2. 待发条目（pending/sending）若幂等键已出现在快照中 → 隐藏（去重）；
 *    failed 条目原样展示（点按可重试）；
 * 3. 流式草稿（streamText 非空）在末尾，带打字光标标记；已被停止/中断、
 *    等快照收口的未完成草稿（streamIncomplete）不再打字：不带光标标记，
 *    并排在待发条目之前（它先于停止之后才发的消息）。
 * 纯函数，单测覆盖。
 */
import type { WireMessage } from '../api/normalize'
import type { IntentionNoticeEvent } from '../ws/stream'
import type { OutboxEntry } from './outbox'

export interface DisplayEntry {
  key: string
  role: 'user' | 'assistant' | 'system'
  content: string
  ts: string
  streaming?: boolean
  outboxState?: 'pending' | 'failed'
  clientMessageId?: string
  /** 未完成回复标记：服务端消息透传，流式草稿由调用方注入。 */
  incomplete?: boolean
  /** 附件资产引用（图片/语音）；无附件不出现该键。 */
  assets?: string[]
  /** 附件种类：image = 图片，其余/缺省 = 语音条。 */
  assetKind?: string
  /** 安排变更通知卡片：按消息流位置渲染，无普通气泡与关闭按钮。 */
  intentionNotice?: IntentionNoticeEvent
}

export function mergeTranscript(
  server: WireMessage[],
  outbox: OutboxEntry[],
  streamText: string | null,
  streamIncomplete?: boolean,
): DisplayEntry[] {
  const out: DisplayEntry[] = []
  const delivered = new Set<string>()
  for (const message of server) {
    if (message.clientMessageId) delivered.add(message.clientMessageId)
    out.push({
      key: `evt:${message.eventId}`,
      role: message.role,
      content: message.content,
      ts: message.ts,
      ...(message.clientMessageId ? { clientMessageId: message.clientMessageId } : {}),
      ...(message.incomplete ? { incomplete: true } : {}),
      ...(message.assets?.length ? { assets: message.assets } : {}),
      ...(message.assetKind ? { assetKind: message.assetKind } : {}),
      ...(message.intentionNotice ? { intentionNotice: message.intentionNotice } : {}),
    })
  }
  const trimmed = (streamText ?? '').trim()
  const draft: DisplayEntry | null = trimmed
    ? {
        key: 'stream',
        role: 'assistant',
        content: streamText ?? '',
        ts: '',
        streaming: !streamIncomplete,
        ...(streamIncomplete ? { incomplete: true } : {}),
      }
    : null
  if (draft && streamIncomplete) out.push(draft)
  for (const entry of outbox) {
    if (entry.state === 'sent') continue
    if (delivered.has(entry.clientMessageId)) continue
    out.push({
      key: `cmid:${entry.clientMessageId}`,
      role: 'user',
      content: entry.text,
      ts: entry.createdAt,
      outboxState: entry.state === 'failed' ? 'failed' : 'pending',
      clientMessageId: entry.clientMessageId,
    })
  }
  if (draft && !streamIncomplete) out.push(draft)
  return out
}
