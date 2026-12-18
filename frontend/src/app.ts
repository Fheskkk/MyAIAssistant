/**
 * app.ts ——应用组合根（测试主缝，冻结形态）：
 * createAssistantApp(opts?) → { app, router }，返回**未挂载**的 Vue App 与 router；
 * main.ts 负责挂载到 #app。opts.apiBase 为测试注入缝（DI，每次调用生效——
 * undefined = 回落当前连接档案；无构建期 env/同源回退）。
 */
import { createApp } from 'vue'
import type { App as VueApp } from 'vue'
import type { Router } from 'vue-router'
import App from './App.vue'
import { setApiBase } from './api/client'
import { createAppRouter } from './router'
import { ensureConnectionProfiles } from './stores/connection'
import { applyTheme, resolveInitialTheme, syncThemePreference } from './stores/theme'
import './style.css'
import './settings.css'

export interface CreateAppOptions {
  /** 测试注入缝：覆盖当前连接档案的 base */
  apiBase?: string
}

export interface AssistantApp {
  app: VueApp<Element>
  router: Router
}

export function createAssistantApp(opts?: CreateAppOptions): AssistantApp {
  setApiBase(opts?.apiBase)
  // 启动即水合连接档案与安全令牌（失败不拦挂载）。
  void ensureConnectionProfiles()
  // 主题挂载即解析应用（挂载即反映存储主题——boot 接线落点 =
  // app.ts 工厂，测试主缝内；解析失败静默，见 stores/theme.ts）
  // 偏好面同步**先于** applyTheme——首访存储缺席时 pref
  // 落 'system'（applyTheme 会把解析值写入存储，其后 stored 已非缺席面）。
  syncThemePreference()
  applyTheme(resolveInitialTheme())
  const router = createAppRouter()
  const app = createApp(App)
  app.use(router)
  return { app, router }
}
