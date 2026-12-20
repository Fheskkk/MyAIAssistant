/**
 * chat/confirmCard ——高危动作确认的终态词表与回执解析（WS 帧 / POST 响应共用）。
 *
 * 契约（ws-protocol.md §2.5）：`confirm_result.status` 只取
 * `executed / rejected / expired / failed / unknown`；同一提案的后到终态覆盖先到。
 * 客户端不在提交时乐观置终态——先看 `POST /chat` 响应的 `confirm`，
 * 或等 WS `confirm_result`；两者都没有时保持「待确认 + 等待回执」。
 *
 * 只认契约里的五种状态；其余值一律非法（调用方据此忽略整帧），
 * 避免把未知状态当成功。
 */

export type ConfirmStatus = 'executed' | 'rejected' | 'expired' | 'failed' | 'unknown'

const CONFIRM_STATUSES: readonly ConfirmStatus[] = [
  'executed',
  'rejected',
  'expired',
  'failed',
  'unknown',
]

/** 服务端状态字符串 → 合法终态；非法/缺失 → null。 */
export function toConfirmStatus(value: unknown): ConfirmStatus | null {
  if (typeof value !== 'string') return null
  return (CONFIRM_STATUSES as readonly string[]).includes(value)
    ? (value as ConfirmStatus)
    : null
}

const STATUS_LABELS: Record<ConfirmStatus, string> = {
  executed: '已确认',
  rejected: '已拒绝',
  expired: '已失效',
  failed: '执行失败',
  unknown: '状态未知',
}

const STATUS_FALLBACK_TEXT: Record<ConfirmStatus, string> = {
  executed: '已确认并执行。',
  rejected: '已拒绝，未执行任何改动。',
  expired: '确认已超时，未执行任何改动。',
  failed: '已确认但执行失败。',
  unknown: '没有找到这次确认的有效记录，未执行任何改动。',
}

/** 卡片状态徽标文案（pending 由调用方显示「待确认」）。 */
export function confirmStatusLabel(status: ConfirmStatus): string {
  return STATUS_LABELS[status]
}

/** 卡片结果文案：优先服务端 message（与 HTTP 响应同源），缺席用契约兜底。 */
export function confirmStatusText(status: ConfirmStatus, message?: string): string {
  const text = typeof message === 'string' ? message.trim() : ''
  return text || STATUS_FALLBACK_TEXT[status]
}

export interface ConfirmOutcome {
  proposalId: string
  status: ConfirmStatus
  message: string
}

/** `POST /chat` 响应体 `confirm: {proposal_id,status,message}` → 终态。
 *  缺提案 id 或状态非法 → null（调用方保持待确认，不臆造成功）。 */
export function parseConfirmOutcome(raw: unknown): ConfirmOutcome | null {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return null
  const body = raw as Record<string, unknown>
  const proposalId = typeof body.proposal_id === 'string' && body.proposal_id
    ? body.proposal_id
    : typeof body.id === 'string' ? body.id : ''
  const status = toConfirmStatus(body.status)
  if (!proposalId || !status) return null
  return {
    proposalId,
    status,
    message: typeof body.message === 'string' ? body.message : '',
  }
}
