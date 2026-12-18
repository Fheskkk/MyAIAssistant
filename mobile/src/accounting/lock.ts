/** 账本应用锁：开关由原生持久化，认证使用生物识别/系统设备凭据。 */
import { Capacitor, registerPlugin } from '@capacitor/core'
import { Preferences } from '@capacitor/preferences'

interface AppLockPlugin {
  isEnabled(): Promise<{ enabled: boolean }>
  setEnabled(options: { enabled: boolean }): Promise<{ enabled: boolean }>
  unlock(): Promise<{ unlocked: boolean; reason?: string }>
}

const AppLock = registerPlugin<AppLockPlugin>('AppLock')
const PREF_KEY = 'mobile.accounting.appLock'

export async function readLockEnabled(): Promise<boolean> {
  if (Capacitor.isNativePlatform()) {
    try {
      return (await AppLock.isEnabled()).enabled
    } catch {
      /* 旧壳/插件缺席时回退本地偏好 */
    }
  }
  try {
    return (await Preferences.get({ key: PREF_KEY })).value === '1'
  } catch {
    return false
  }
}

export async function setLockEnabled(enabled: boolean): Promise<void> {
  if (Capacitor.isNativePlatform()) {
    try {
      await AppLock.setEnabled({ enabled })
      return
    } catch {
      /* 回退偏好，下次进入仍由 Web 层决定是否请求认证 */
    }
  }
  await Preferences.set({ key: PREF_KEY, value: enabled ? '1' : '0' })
}

export type UnlockResult = 'unlocked' | 'cancelled' | 'unavailable'

export async function unlockLedger(): Promise<UnlockResult> {
  if (!Capacitor.isNativePlatform()) return 'unlocked'
  try {
    const result = await AppLock.unlock()
    if (result.unlocked) return 'unlocked'
    return result.reason === 'no-lock-screen' ? 'unavailable' : 'cancelled'
  } catch {
    return 'unavailable'
  }
}
