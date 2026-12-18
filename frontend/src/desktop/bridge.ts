/** 桌面主窗桥接：只读 withGlobalTauri 暴露的全局对象（Tauri 是唯一正式入口）。 */
interface DesktopWindowHandle {
  startDragging?: () => Promise<void>
  minimize?: () => Promise<void>
  toggleMaximize?: () => Promise<void>
  close?: () => Promise<void>
}

/** 桌面壳全局桥：调用面用于形象显隐，事件面用于订阅跨窗口可见性变化。 */
interface DesktopShellGlobal {
  core?: {
    invoke?: <T>(command: string, args?: Record<string, unknown>) => Promise<T>
  }
  event?: {
    listen?: <T>(event: string, handler: (event: { payload: T }) => void) => Promise<() => void>
  }
}

/** 形象窗口可见性变更事件（壳侧托盘/右键隐藏/设置页开关共用同一广播）。 */
const OVERLAY_VISIBILITY_EVENT = 'overlay-visibility-changed'

interface DesktopGlobal {
  window?: {
    getCurrentWindow?: () => DesktopWindowHandle
  }
}

function currentWindow(): DesktopWindowHandle | null {
  if (typeof window === 'undefined') return null
  const bridge = (window as unknown as { __TAURI__?: DesktopGlobal }).__TAURI__
  try {
    return bridge?.window?.getCurrentWindow?.() ?? null
  } catch {
    return null
  }
}

export function startDesktopDrag(): void {
  const handle = currentWindow()
  if (!handle?.startDragging) return
  try {
    void handle.startDragging().catch(() => {})
  } catch {
    /* 非拖拽区域或桥拒绝时保持静态 */
  }
}

export function desktopWindowAction(action: 'minimize' | 'toggleMaximize' | 'close'): void {
  const handle = currentWindow()
  const fn = handle?.[action]
  if (!handle || typeof fn !== 'function') return
  try {
    void fn.call(handle).catch(() => {})
  } catch {
    /* 桥缺席（测试）或权限拒绝时无操作 */
  }
}

// ── 形象窗口显隐（设置页开关 ↔ 托盘「显示形象」同一壳侧状态源）────────────

function shellBridge(): DesktopShellGlobal | null {
  if (typeof window === 'undefined') return null
  return (window as unknown as { __TAURI__?: DesktopShellGlobal }).__TAURI__ ?? null
}

/** 读取形象窗口当前可见性；非桌面壳（浏览器调试）返回 null。 */
export async function readOverlayVisible(): Promise<boolean | null> {
  const invoke = shellBridge()?.core?.invoke
  if (typeof invoke !== 'function') return null
  try {
    return (await invoke<boolean>('overlay_get_visible')) === true
  } catch {
    return null
  }
}

/** 显隐形象窗口（壳侧同时回写托盘 check）；返回生效后的可见性。 */
export async function setOverlayVisible(visible: boolean): Promise<boolean> {
  const invoke = shellBridge()?.core?.invoke
  if (typeof invoke !== 'function') throw new Error('仅桌面客户端支持显隐形象')
  return (await invoke<boolean>('overlay_set_visible', { visible })) === true
}

/** 订阅形象窗口可见性变化（托盘点击/形象右键隐藏都会广播）；返回取消函数。 */
export async function subscribeOverlayVisibilityChanged(
  handler: (visible: boolean) => void,
): Promise<(() => void) | null> {
  const listen = shellBridge()?.event?.listen
  if (typeof listen !== 'function') return null
  try {
    return await listen<boolean>(OVERLAY_VISIBILITY_EVENT, (event) => {
      if (typeof event?.payload === 'boolean') handler(event.payload)
    })
  } catch {
    return null
  }
}

const MAX_APP_ICON_BYTES = 16 * 1024 * 1024

/** 将本次点击时的 AI 头像保存为桌面图标；壳侧保存成功后自动重启。 */
export async function applyAvatarAsAppIcon(avatarUrl: string): Promise<void> {
  const invoke = shellBridge()?.core?.invoke
  if (typeof invoke !== 'function') throw new Error('仅桌面客户端支持设置 APP 图标')
  if (!avatarUrl) throw new Error('当前 AI 助手尚未设置头像')

  // 只在用户确认后读取一次，不订阅后续头像变化，避免后台任务与换头像竞态。
  const response = await fetch(avatarUrl, { cache: 'no-store' })
  if (!response.ok) throw new Error(`头像读取失败（HTTP ${response.status}）`)
  const bytes = new Uint8Array(await response.arrayBuffer())
  if (bytes.length > MAX_APP_ICON_BYTES) throw new Error('头像文件不能超过 16 MB')
  await invoke<void>('app_icon_set_from_avatar', { bytes: Array.from(bytes) })
}

/**
 * AI 头像更换后自动同步桌面图标（主窗口 + 托盘），不重启应用。
 * 非桌面壳/读取失败/壳侧拒绝时静默返回 false——图标同步是增强面。
 */
export async function syncAvatarAsAppIcon(avatarUrl: string): Promise<boolean> {
  const invoke = shellBridge()?.core?.invoke
  if (typeof invoke !== 'function' || !avatarUrl) return false
  try {
    const response = await fetch(avatarUrl, { cache: 'no-store' })
    if (!response.ok) return false
    const bytes = new Uint8Array(await response.arrayBuffer())
    if (!bytes.length || bytes.length > MAX_APP_ICON_BYTES) return false
    await invoke<void>('app_icon_sync_from_avatar', { bytes: Array.from(bytes) })
    return true
  } catch {
    return false
  }
}
