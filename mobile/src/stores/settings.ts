/**
 * stores/settings ——连接与令牌的本地配置（Capacitor Preferences 持久化）。
 *
 * Android 上 Preferences = SharedPreferences（应用私有目录），v1 不引入
 * Keystore 加密：个人局域网场景可接受，令牌泄露面 = 设备被 root/被物理取走。
 * 浏览器 dev 下自动回落 localStorage。
 */
import { Preferences } from '@capacitor/preferences'
import { reactive } from 'vue'

export interface AppSettings {
  serverBase: string
  apiToken: string
  githubToken: string
  lastSessionId: string
}

const KEY_PREFIX = 'mobile.'

export const settings = reactive<AppSettings>({
  serverBase: '',
  apiToken: '',
  githubToken: '',
  lastSessionId: '',
})

function normalizeBase(value: string): string {
  let text = (value ?? '').trim()
  while (text.length > 1 && text.endsWith('/')) text = text.slice(0, -1)
  return text
}

export async function loadSettings(): Promise<void> {
  const keys = ['serverBase', 'apiToken', 'githubToken', 'lastSessionId'] as const
  const values = await Promise.all(
    keys.map(async (key) => {
      try {
        const result = await Preferences.get({ key: KEY_PREFIX + key })
        return result.value ?? ''
      } catch {
        return ''
      }
    }),
  )
  settings.serverBase = normalizeBase(values[0])
  settings.apiToken = values[1]
  settings.githubToken = values[2]
  settings.lastSessionId = values[3]
}

export async function updateSettings(patch: Partial<AppSettings>): Promise<void> {
  const entries = Object.entries(patch) as Array<[keyof AppSettings, string]>
  for (const [key, value] of entries) {
    if (key === 'serverBase') settings.serverBase = normalizeBase(value)
    else settings[key] = value
    try {
      await Preferences.set({ key: KEY_PREFIX + key, value: settings[key] })
    } catch {
      /* 存储不可用：仅内存态继续（进程内切换仍生效） */
    }
  }
}
