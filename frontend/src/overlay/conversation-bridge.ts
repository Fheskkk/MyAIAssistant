/**
 * overlay/conversation-bridge —— 主窗与形象窗口（overlay）的「有新消息」通知面。
 *
 * 单时间线：一个服务端只有一条全局时间线，主窗与 overlay 各自连接同一条下行
 * `/stream`，广播帧天然一致，不再传递、存储或复用任何 session_id。
 * 本模块只保留一条最小跨窗通道（零 Tauri npm 包依赖，沿用 window.__TAURI__ 全局桥）：
 * - 回合变更事件：`overlay-conversation-changed`（payload = {kind}）。
 *   kind = user（用户转写已落账）/ assistant（本轮回复已结束），供主窗做计数刷新等
 *   轻量收尾；消息内容本身由同一条广播流送达。
 *
 * 测试环境无全局桥 → 事件面全部静默缺席（桌面主窗零影响）。
 */
const CHANGE_EVENT = 'overlay-conversation-changed'

export interface OverlayConversationChange {
  /** user = 用户转写已落账；assistant = 本轮回复已结束 */
  kind: 'user' | 'assistant'
}

interface TauriEventApi {
  emit?: (event: string, payload?: unknown) => Promise<unknown>
  listen?: <T>(event: string, handler: (event: { payload: T }) => void) => Promise<() => void>
}

function eventBridge(): TauriEventApi | null {
  if (typeof window === 'undefined') return null
  const bridge = (window as unknown as { __TAURI__?: { event?: TauriEventApi } }).__TAURI__
  return bridge?.event ?? null
}

/** overlay → 主窗：本轮有新落账内容（无桥静默） */
export function notifyOverlayConversationChanged(change: OverlayConversationChange): void {
  const emit = eventBridge()?.emit
  if (typeof emit !== 'function') return
  try {
    void Promise.resolve(emit(CHANGE_EVENT, { kind: change.kind })).catch(() => {})
  } catch {
    /* 桥缺席/拒绝：跨窗通知静默降级 */
  }
}

/** 主窗订阅 overlay 回合变更；返回取消函数（无桥 = null） */
export async function subscribeOverlayConversationChanged(
  handler: (change: OverlayConversationChange) => void,
): Promise<(() => void) | null> {
  const listen = eventBridge()?.listen
  if (typeof listen !== 'function') return null
  try {
    return await listen<OverlayConversationChange>(CHANGE_EVENT, (event) => {
      const payload = event?.payload
      if (!payload || typeof payload !== 'object') return
      handler({ kind: payload?.kind === 'assistant' ? 'assistant' : 'user' })
    })
  } catch {
    return null
  }
}

/** 服务端 user_message 投影是否为新消息（eventId 去重；空 id 不上屏） */
export function isNewUserMessage(
  entries: ReadonlyArray<{ eventId?: string }>,
  eventId: string,
): boolean {
  return !!eventId && !entries.some((entry) => entry.eventId === eventId)
}
