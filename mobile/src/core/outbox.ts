/**
 * core/outbox ——离线发送队列（纯数据形态 + 校验/退避规则）。
 *
 * 生命周期：pending（待发送/待重试）→ sending（POST 在飞）→ sent（202 已落盘，
 * 等历史快照确认后出队）→ 出队；失败分支 failed（400 等显式拒绝，用户点按重试）。
 * 应用被杀后：pending/sending 在下次启动时统一回到 pending 重新对账/重发；
 * sent 保留到历史确认（幂等键兜底，重复 POST 也不会产生第二条消息）。
 */

export type OutboxState = 'pending' | 'sending' | 'sent' | 'failed'

/**
 * 服务器分区键：规范化地址 + 令牌 → 稳定短哈希。
 *
 * 待发队列与“上次会话”按此分区落盘：切换服务器后只会读新分区的数据，
 * 旧队列留在原分区，不会被发到新服务器。令牌不明文进存储键。
 */
export function serverPartitionId(base: string, token: string): string {
  const input = `${(base ?? '').trim()}\n${(token ?? '').trim()}`
  let hash = 0x811c9dc5
  for (let index = 0; index < input.length; index += 1) {
    hash ^= input.charCodeAt(index)
    hash = Math.imul(hash, 0x01000193)
  }
  return (hash >>> 0).toString(16).padStart(8, '0')
}

export interface OutboxEntry {
  clientMessageId: string
  sessionId: string
  text: string
  createdAt: string
  attempts: number
  state: OutboxState
}

const STATES: ReadonlySet<string> = new Set(['pending', 'sending', 'sent', 'failed'])

export function parseOutbox(raw: string | null): OutboxEntry[] {
  if (!raw) return []
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return []
  }
  if (!Array.isArray(parsed)) return []
  const seen = new Set<string>()
  const out: OutboxEntry[] = []
  for (const item of parsed) {
    if (!item || typeof item !== 'object') continue
    const row = item as Record<string, unknown>
    const clientMessageId = typeof row.clientMessageId === 'string' ? row.clientMessageId : ''
    const sessionId = typeof row.sessionId === 'string' ? row.sessionId : ''
    const text = typeof row.text === 'string' ? row.text : ''
    if (!clientMessageId || !sessionId || !text) continue
    if (seen.has(clientMessageId)) continue
    seen.add(clientMessageId)
    const state = typeof row.state === 'string' && STATES.has(row.state) ? row.state : 'pending'
    // 进程重启：在飞/已发未确认的条目回到待发送（幂等键保证不重复落账）
    out.push({
      clientMessageId,
      sessionId,
      text,
      createdAt: typeof row.createdAt === 'string' ? row.createdAt : '',
      attempts: typeof row.attempts === 'number' && row.attempts >= 0 ? Math.floor(row.attempts) : 0,
      state: state === 'failed' ? 'failed' : 'pending',
    })
  }
  return out
}

/** 网络类失败的退避阶梯（毫秒；超出取末档）。 */
export const RETRY_DELAYS_MS = [2000, 5000, 15000, 60000, 300000]

export function retryDelayMs(attempts: number): number {
  const index = Math.min(Math.max(attempts, 1) - 1, RETRY_DELAYS_MS.length - 1)
  return RETRY_DELAYS_MS[index]
}

/** 历史快照中的幂等键集合（出队判定：快照出现 = 服务端已落账）。 */
export function deliveredClientIds(
  messages: Array<{ clientMessageId?: string }>,
): Set<string> {
  const out = new Set<string>()
  for (const message of messages) {
    if (message.clientMessageId) out.add(message.clientMessageId)
  }
  return out
}
