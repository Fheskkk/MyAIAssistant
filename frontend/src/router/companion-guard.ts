/**
 * 桌面主窗陪伴入口守卫（Tauri 桌面-only）。
 *
 * CompanionView 是单页双形态：`?mode=overlay` 是独立形象窗口本体，必须放行；
 * 主窗的普通 `/companion` 页已随浏览器产品路径退场，直接输入 hash 也回对话页。
 */
export interface CompanionGuardLocation {
  name?: unknown
  query?: Record<string, unknown>
}

/** true = 重定向回对话页 */
export function shouldRedirectCompanion(location: CompanionGuardLocation): boolean {
  if (location.name !== 'companion') return false
  if (location.query?.mode === 'overlay') return false
  return true
}
