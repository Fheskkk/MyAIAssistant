/**
 * overlay/conversation-bridge —— 主窗与形象窗口（overlay）的会话协作面。
 *
 * 背景：主窗与 overlay 是独立 webview / 独立 store，路由 query 互不可见。本模块
 * 只交付两条最小通道（零 Tauri npm 包依赖，沿用 window.__TAURI__ 全局桥）：
 * - 当前会话快照：localStorage `assistant_current_session`（overlay 与主窗同源共享；
 *   存储不可用时退化内存值）。overlay 语音优先复用主窗当前 sid，避免每次新建会话
 *   造成上下文断裂；主窗 /new 显式清空后，下一轮语音才另起会话。
 * - 回合变更事件：`overlay-conversation-changed`（payload = {sessionId, kind}）。
 *   主窗据此让无 WS 的全局时间线失效重拉；有同 sid WS 的形态自行去重忽略。
 *
 * 测试环境无全局桥 → 事件面全部静默缺席（桌面主窗零影响）。
 */
const SESSION_KEY = 'assistant_current_session'
const CHANGE_EVENT = 'overlay-conversation-changed'

export interface OverlayConversationChange {
  sessionId: string
  /** user = 用户转写已落账；assistant = 本轮回复已结束 */
  kind: 'user' | 'assistant'
}

interface TauriEventApi {
  emit?: (event: string, payload?: unknown) => Promise<unknown>
  listen?: <T>(event: string, handler: (event: { payload: T }) => void) => Promise<() => void>
}

/** 存储不可用时的内存回退（同进程内仍可复用） */
let memorySessionId = ''

function eventBridge(): TauriEventApi | null {
  if (typeof window === 'undefined') return null
  const bridge = (window as unknown as { __TAURI__?: { event?: TauriEventApi } }).__TAURI__
  return bridge?.event ?? null
}

/** 读取主窗当前会话 id（'' = 尚无当前会话） */
export function readCurrentSessionId(): string {
  try {
    return localStorage.getItem(SESSION_KEY) || memorySessionId
  } catch {
    return memorySessionId
  }
}

/** 发布/清空主窗当前会话 id（空串 = 清空） */
export function publishCurrentSessionId(sid: string): void {
  const value = sid || ''
  memorySessionId = value
  try {
    if (value) localStorage.setItem(SESSION_KEY, value)
    else localStorage.removeItem(SESSION_KEY)
  } catch {
    /* 存储不可用：内存态仍生效 */
  }
}

/** overlay → 主窗：本轮有新落账内容（无桥静默） */
export function notifyOverlayConversationChanged(change: OverlayConversationChange): void {
  const emit = eventBridge()?.emit
  if (typeof emit !== 'function' || !change.sessionId) return
  try {
    void Promise.resolve(emit(CHANGE_EVENT, change)).catch(() => {})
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
      if (!payload || typeof payload.sessionId !== 'string' || !payload.sessionId) return
      handler({
        sessionId: payload.sessionId,
        kind: payload.kind === 'assistant' ? 'assistant' : 'user',
      })
    })
  } catch {
    return null
  }
}

/**
 * 主窗是否需要因 overlay 回合通知失效重拉全局时间线。
 * 仅「无 routable sid 且本窗尚未建会话」的全局时间线成立；单会话窗与
 * 裸发已建 sid 的形态都有 WS 实时消费，重拉会与流式帧重复。
 */
export function shouldReloadGlobalTimeline(routeSession: string, sessionId: string): boolean {
  return !routeSession && !sessionId
}

/** 服务端 user_message 投影是否为新消息（eventId 去重；空 id 不上屏） */
export function isNewUserMessage(
  entries: ReadonlyArray<{ eventId?: string }>,
  eventId: string,
): boolean {
  return !!eventId && !entries.some((entry) => entry.eventId === eventId)
}
