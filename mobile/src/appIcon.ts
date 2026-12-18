/** 安卓桌面图标选择：仅切换 APK 内预置的 default / ai 两个 activity-alias。 */
import { Capacitor, registerPlugin } from '@capacitor/core'

export type AppIconChoice = 'default' | 'ai'

interface AppIconPlugin {
  get(): Promise<{ choice?: string }>
  set(options: { choice: AppIconChoice }): Promise<{ choice: AppIconChoice }>
}

const AppIcon = registerPlugin<AppIconPlugin>('AppIcon')

export function appIconSupported(): boolean {
  return Capacitor.isNativePlatform() && Capacitor.getPlatform() === 'android'
}

export async function getAppIconChoice(): Promise<AppIconChoice> {
  if (!appIconSupported()) return 'default'
  try {
    const result = await AppIcon.get()
    return result?.choice === 'ai' ? 'ai' : 'default'
  } catch {
    return 'default'
  }
}

export async function applyAppIconChoice(choice: AppIconChoice): Promise<void> {
  if (!appIconSupported()) throw new Error('仅安卓 APP 支持更换桌面图标')
  if (choice !== 'default' && choice !== 'ai') throw new Error('未知图标选项')
  await AppIcon.set({ choice })
}
