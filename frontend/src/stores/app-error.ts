import { ref } from 'vue'

/**
 * stores/app-error ——全局错误态容器（对应 App.vue 中的全局错误态容器）。
 * 视图内可恢复错误各自就近展示（error-banner），此处只收骨架级（路由装配失败等）。
 */
export const appError = ref('')

export const AUTH_APP_ERROR =
  '连接后端失败（HTTP 401）：访问令牌缺失或已被拒绝——请在「设置 · 连接」页检查访问令牌'

export function reportAppError(message: string): void {
  appError.value = message
}

export function clearAppError(): void {
  appError.value = ''
}

/** 认证恢复后只清 401 横幅，保留路由装配等其他全局错误。 */
export function clearAuthAppError(): void {
  if (appError.value === AUTH_APP_ERROR) clearAppError()
}
