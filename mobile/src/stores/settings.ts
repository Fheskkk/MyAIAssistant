/**
 * stores/settings ——连接与令牌的本地配置（Capacitor Preferences 持久化）。
 *
 * Android 上 Preferences = SharedPreferences（应用私有目录），v1 不引入
 * Keystore 加密：个人局域网场景可接受，令牌泄露面 = 设备被 root/被物理取走。
 * 浏览器 dev 下自动回落 localStorage。
 *
 * 「上次会话编号」按服务器地址 + 令牌分区保存：切换服务器后恢复的是该服务器
 * 自己的会话；旧分区的值原样留在旧分区，不与新服务器串台。
 */
import { Preferences } from '@capacitor/preferences'
import { reactive } from 'vue'

import { serverPartitionId } from '../core/outbox'

export interface AppSettings {
  serverBase: string
  apiToken: string
  githubToken: string
  lastSessionId: string
  /** 冷启动首页；只在 App 冷启动且没有账本 Alias/小部件意图时生效。 */
  launchTab: LaunchTab
}

export type LaunchTab = 'chat' | 'accounting' | 'avatar' | 'mine'

export const LAUNCH_TABS: { key: LaunchTab; label: string }[] = [
  { key: 'chat', label: '对话' },
  { key: 'accounting', label: '记账' },
  { key: 'avatar', label: '形象' },
  { key: 'mine', label: '我的' },
]

const KEY_PREFIX = 'mobile.'
const GITHUB_TOKEN_KEY = KEY_PREFIX + 'githubToken'
const LEGACY_SESSION_KEY = KEY_PREFIX + 'lastSessionId'
const LAUNCH_TAB_KEY = KEY_PREFIX + 'launchTab'

function normalizeLaunchTab(value: string): LaunchTab {
  return LAUNCH_TABS.some((item) => item.key === value) ? (value as LaunchTab) : 'chat'
}

export const settings = reactive<AppSettings>({
  serverBase: '',
  apiToken: '',
  githubToken: '',
  lastSessionId: '',
  launchTab: 'chat',
})

function normalizeBase(value: string): string {
  let text = (value ?? '').trim()
  while (text.length > 1 && text.endsWith('/')) text = text.slice(0, -1)
  return text
}

function sessionKey(base: string, token: string): string {
  return `${LEGACY_SESSION_KEY}.${serverPartitionId(base, token)}`
}

async function readPreference(key: string): Promise<string> {
  try {
    const result = await Preferences.get({ key })
    return result.value ?? ''
  } catch {
    return ''
  }
}

async function writePreference(key: string, value: string): Promise<void> {
  try {
    await Preferences.set({ key, value })
  } catch {
    /* 存储不可用：仅内存态继续（进程内切换仍生效） */
  }
}

/** 读取当前分区保存的上次会话编号。 */
async function readPartitionSession(): Promise<string> {
  return readPreference(sessionKey(settings.serverBase, settings.apiToken))
}

/**
 * 旧版本把上次会话编号存在全局键里：只在启动时迁移一次到当前服务器分区，
 * 并删掉旧键——否则之后切换到新服务器会把旧服务器的会话编号带过去。
 */
async function migrateLegacySession(): Promise<string> {
  const current = await readPartitionSession()
  if (current) return current
  const legacy = await readPreference(LEGACY_SESSION_KEY)
  if (!legacy) return ''
  await writePreference(sessionKey(settings.serverBase, settings.apiToken), legacy)
  try {
    await Preferences.remove({ key: LEGACY_SESSION_KEY })
  } catch {
    /* 删除失败也不再用它：读取只认分区键 */
  }
  return legacy
}

export async function loadSettings(): Promise<void> {
  const [serverBase, apiToken, githubToken, launchTab] = await Promise.all([
    readPreference(KEY_PREFIX + 'serverBase'),
    readPreference(KEY_PREFIX + 'apiToken'),
    readPreference(GITHUB_TOKEN_KEY),
    readPreference(LAUNCH_TAB_KEY),
  ])
  settings.serverBase = normalizeBase(serverBase)
  settings.apiToken = apiToken
  settings.githubToken = githubToken
  settings.launchTab = normalizeLaunchTab(launchTab)
  settings.lastSessionId = await migrateLegacySession()
}

export async function updateSettings(patch: Partial<AppSettings>): Promise<void> {
  const baseBefore = settings.serverBase
  const tokenBefore = settings.apiToken
  const connectionChanged =
    (patch.serverBase !== undefined || patch.apiToken !== undefined) &&
    (normalizeBase(patch.serverBase ?? settings.serverBase) !== baseBefore ||
      (patch.apiToken ?? settings.apiToken) !== tokenBefore)

  if (patch.serverBase !== undefined) settings.serverBase = normalizeBase(patch.serverBase)
  if (patch.apiToken !== undefined) settings.apiToken = patch.apiToken
  if (patch.githubToken !== undefined) settings.githubToken = patch.githubToken
  if (patch.lastSessionId !== undefined) settings.lastSessionId = patch.lastSessionId
  if (patch.launchTab !== undefined) settings.launchTab = normalizeLaunchTab(patch.launchTab)

  const writes: Array<Promise<void>> = []
  if (patch.serverBase !== undefined) {
    writes.push(writePreference(KEY_PREFIX + 'serverBase', settings.serverBase))
  }
  if (patch.apiToken !== undefined) {
    writes.push(writePreference(KEY_PREFIX + 'apiToken', settings.apiToken))
  }
  if (patch.githubToken !== undefined) {
    writes.push(writePreference(GITHUB_TOKEN_KEY, settings.githubToken))
  }
  if (patch.launchTab !== undefined) {
    writes.push(writePreference(LAUNCH_TAB_KEY, settings.launchTab))
  }

  if (connectionChanged) {
    // 分区归属变了：只读该分区自己的上次会话（旧分区的值留在原分区）
    settings.lastSessionId = await readPartitionSession()
    writes.push(
      writePreference(sessionKey(settings.serverBase, settings.apiToken), settings.lastSessionId),
    )
  } else if (patch.lastSessionId !== undefined) {
    writes.push(
      writePreference(sessionKey(settings.serverBase, settings.apiToken), settings.lastSessionId),
    )
  }
  await Promise.all(writes)
}
