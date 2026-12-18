/**
 * overlay/parts-bridge —— 形象窗口与独立「形象控制」面板窗口的跨窗通道。
 *
 * 零 Tauri npm 包依赖，沿用 window.__TAURI__.event 全局桥；测试/Web 环境无桥时
 * 全部静默。事件：
 * - companion-parts-snapshot：overlay → 面板（目录 + 加载/错误态 + 表情/动作能力与激活态）
 * - companion-parts-request：面板 → overlay（请求当前快照）
 */
export interface CompanionPartRow {
  id: string
  name: string
}

export interface CompanionCapabilityRow {
  id: string
  kind: string
  name: string
  supported: boolean
}

export interface CompanionPartsSnapshot {
  displayName: string
  parts: CompanionPartRow[]
  loading: boolean
  error: string
  capabilities: CompanionCapabilityRow[]
  activeExpressions: string[]
  actionBusyId: string
  capabilityError: string
}

interface TauriEventApi {
  emit?: (event: string, payload?: unknown) => Promise<unknown>
  listen?: <T>(event: string, handler: (event: { payload: T }) => void) => Promise<() => void>
}

const SNAPSHOT_EVENT = 'companion-parts-snapshot'
const REQUEST_EVENT = 'companion-parts-request'
const EXPRESSION_EVENT = 'companion-expression-toggle'
const EXPRESSION_CLEAR_EVENT = 'companion-expressions-clear'
const ACTION_EVENT = 'companion-action-play'

function eventBridge(): TauriEventApi | null {
  if (typeof window === 'undefined') return null
  const bridge = (window as unknown as { __TAURI__?: { event?: TauriEventApi } }).__TAURI__
  return bridge?.event ?? null
}

function emit(event: string, payload?: unknown): void {
  const emitFn = eventBridge()?.emit
  if (typeof emitFn !== 'function') return
  try {
    void Promise.resolve(emitFn(event, payload)).catch(() => {})
  } catch {
    /* 桥缺席/拒绝：跨窗通道静默降级 */
  }
}

async function listen<T>(
  event: string,
  handler: (payload: T) => void,
): Promise<(() => void) | null> {
  const listenFn = eventBridge()?.listen
  if (typeof listenFn !== 'function') return null
  try {
    return await listenFn<T>(event, (eventPayload) => {
      handler(eventPayload?.payload)
    })
  } catch {
    return null
  }
}

export function publishCompanionPartsSnapshot(snapshot: CompanionPartsSnapshot): void {
  emit(SNAPSHOT_EVENT, snapshot)
}

export function requestCompanionPartsSnapshot(): void {
  emit(REQUEST_EVENT)
}

export function publishCompanionExpressionToggle(id: string): void {
  if (id) emit(EXPRESSION_EVENT, { id })
}

export function publishCompanionExpressionsClear(): void {
  emit(EXPRESSION_CLEAR_EVENT)
}

export function publishCompanionAction(id: string): void {
  if (id) emit(ACTION_EVENT, { id })
}

/** 面板订阅 overlay 快照；返回取消函数（无桥 = null）。 */
export async function subscribeCompanionPartsSnapshot(
  handler: (snapshot: CompanionPartsSnapshot) => void,
): Promise<(() => void) | null> {
  return listen<CompanionPartsSnapshot>(SNAPSHOT_EVENT, (payload) => {
    if (!payload || typeof payload !== 'object') return
    handler({
      displayName: typeof payload.displayName === 'string' ? payload.displayName : '',
      parts: Array.isArray(payload.parts) ? payload.parts : [],
      loading: Boolean(payload.loading),
      error: typeof payload.error === 'string' ? payload.error : '',
      capabilities: Array.isArray(payload.capabilities)
        ? payload.capabilities.filter((item) => item && typeof item.id === 'string').map((item) => ({
            id: item.id,
            kind: typeof item.kind === 'string' ? item.kind : '',
            name: typeof item.name === 'string' ? item.name : item.id,
            supported: item.supported !== false,
          }))
        : [],
      activeExpressions: Array.isArray(payload.activeExpressions)
        ? payload.activeExpressions.filter((id) => typeof id === 'string')
        : [],
      actionBusyId: typeof payload.actionBusyId === 'string' ? payload.actionBusyId : '',
      capabilityError: typeof payload.capabilityError === 'string' ? payload.capabilityError : '',
    })
  })
}

export interface CompanionPartsCommandHandlers {
  onRequest: () => void
  onExpressionToggle?: (id: string) => void
  onExpressionsClear?: () => void
  onAction?: (id: string) => void
}

/** overlay 订阅面板命令；返回取消函数（无桥 = null）。 */
export async function subscribeCompanionPartsCommands(
  handlers: CompanionPartsCommandHandlers,
): Promise<(() => void) | null> {
  const unsubscribers: Array<() => void> = []
  const requestUnsub = await listen(REQUEST_EVENT, () => handlers.onRequest())
  if (requestUnsub) unsubscribers.push(requestUnsub)
  const expressionUnsub = await listen<{ id?: unknown }>(EXPRESSION_EVENT, (payload) => {
    if (typeof payload?.id === 'string' && payload.id) handlers.onExpressionToggle?.(payload.id)
  })
  if (expressionUnsub) unsubscribers.push(expressionUnsub)
  const clearUnsub = await listen(EXPRESSION_CLEAR_EVENT, () => handlers.onExpressionsClear?.())
  if (clearUnsub) unsubscribers.push(clearUnsub)
  const actionUnsub = await listen<{ id?: unknown }>(ACTION_EVENT, (payload) => {
    if (typeof payload?.id === 'string' && payload.id) handlers.onAction?.(payload.id)
  })
  if (actionUnsub) unsubscribers.push(actionUnsub)
  if (!unsubscribers.length) return null
  return () => {
    for (const unsubscribe of unsubscribers) {
      try {
        unsubscribe()
      } catch {
        /* 已释放：静默 */
      }
    }
  }
}
