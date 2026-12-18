/**
 * overlay/window-actions —— 形象窗口的壳能力适配面。
 *
 * 只读 window.__TAURI__ 全局桥（withGlobalTauri），零 Tauri npm 包依赖；
 * 测试环境桥缺席时全部静默。拖动走窗口 API（复用 overlay 专属
 * core:window:allow-start-dragging capability）；菜单动作走壳侧自定义命令。
 */
export type OverlayWindowAction = 'overlay_open_main' | 'overlay_hide' | 'overlay_quit'

/** 形象窗口八向缩放边/角（与 Tauri startResizeDragging 的 ResizeDirection 同名）。 */
export type OverlayResizeDirection =
  | 'North'
  | 'South'
  | 'East'
  | 'West'
  | 'NorthEast'
  | 'NorthWest'
  | 'SouthEast'
  | 'SouthWest'

interface TauriWindowHandle {
  startDragging?: () => Promise<void>
  startResizeDragging?: (direction: string) => Promise<void>
}

interface TauriGlobal {
  core?: {
    invoke?: (command: string, args?: Record<string, unknown>) => Promise<unknown>
  }
  window?: {
    getCurrentWindow?: () => TauriWindowHandle
  }
}

function bridge(): TauriGlobal | null {
  if (typeof window === 'undefined') return null
  return (window as unknown as { __TAURI__?: TauriGlobal }).__TAURI__ ?? null
}

/** 阈值拖动触发原生窗口移动：桥缺席或调用失败返回 false（保留点击语义） */
export function startOverlayWindowDrag(): boolean {
  const current = bridge()?.window?.getCurrentWindow?.()
  const start = current?.startDragging
  if (typeof start !== 'function') return false
  try {
    void Promise.resolve(start.call(current)).catch(() => {})
    return true
  } catch {
    return false
  }
}

/** 边/角抓手触发原生窗口缩放（os 级拖拽；桥缺席/失败返回 false）。 */
export function startOverlayWindowResize(
  direction: OverlayResizeDirection = 'SouthEast',
): boolean {
  const current = bridge()?.window?.getCurrentWindow?.()
  const start = current?.startResizeDragging
  if (typeof start !== 'function') return false
  try {
    void Promise.resolve(start.call(current, direction)).catch(() => {})
    return true
  } catch {
    return false
  }
}

/** 恢复 remembered 窗口尺寸（壳侧自定义命令；桥缺席静默）。 */
export function setOverlayWindowSize(width: number, height: number): void {
  if (!Number.isFinite(width) || !Number.isFinite(height) || width < 1 || height < 1) return
  const invoke = bridge()?.core?.invoke
  if (typeof invoke !== 'function') return
  try {
    void invoke('overlay_set_size', { width, height }).catch(() => {})
  } catch {
    /* 桥缺席/拒绝：保持配置窗口尺寸 */
  }
}

/** 打开独立部件面板窗口（壳侧定位到形象窗口右侧；桥缺席静默）。 */
export function openOverlayPartsPanel(): void {
  const invoke = bridge()?.core?.invoke
  if (typeof invoke !== 'function') return
  try {
    void invoke('overlay_parts_open').catch(() => {})
  } catch {
    /* 桥缺席/拒绝：面板保持关闭 */
  }
}

/** 切换独立部件面板窗口（已打开则关闭；面板不可见时再次点击可恢复）。 */
export function toggleOverlayPartsPanel(): void {
  const invoke = bridge()?.core?.invoke
  if (typeof invoke !== 'function') return
  try {
    void invoke('overlay_parts_toggle').catch(() => {})
  } catch {
    /* 桥缺席/拒绝：静默 */
  }
}

/** 关闭独立部件面板窗口。 */
export function closeOverlayPartsPanel(): void {
  const invoke = bridge()?.core?.invoke
  if (typeof invoke !== 'function') return
  try {
    void invoke('overlay_parts_close').catch(() => {})
  } catch {
    /* 桥缺席/拒绝：静默 */
  }
}

/** 右键菜单动作：打开主窗口 / 隐藏形象 / 退出应用 */
export function invokeOverlayWindowAction(action: OverlayWindowAction): void {
  const invoke = bridge()?.core?.invoke
  if (typeof invoke !== 'function') return
  try {
    void invoke(action).catch(() => {})
  } catch {
    /* 桥缺席/拒绝：菜单动作静默降级 */
  }
}
