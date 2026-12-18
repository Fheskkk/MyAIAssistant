/**
 * Capacitor 壳配置。
 *
 * androidScheme 'http'：页面 origin = http://localhost（Chromium 仍视为
 * 安全上下文）。局域网后端多为 http://<PC-IP>:8800，若页面跑在 https
 * 本地域会触发混合内容拦截；http 同协议直连，配合 AndroidManifest 的
 * usesCleartextTraffic 放行明文流量（局域网自托管场景，见 README）。
 */
import type { CapacitorConfig } from '@capacitor/cli'

const config: CapacitorConfig = {
  appId: 'com.assistant.mobile',
  appName: 'MyAIAssistant',
  webDir: 'dist',
  server: {
    androidScheme: 'http',
  },
}

export default config
