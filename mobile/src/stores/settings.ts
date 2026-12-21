/**
 * stores/settings ——连接与令牌的本地配置（Capacitor Preferences 持久化）。
 *
 * Android 上 Preferences = SharedPreferences（应用私有目录），v1 不引入
 * Keystore 加密：个人局域网场景可接受，令牌泄露面 = 设备被 root/被物理取走。
 * 浏览器 dev 下自动回落 localStorage。
 *
 * 单时间线：客户端不保存会话身份；旧版本写入的 lastSessionId（全局键与按服务器
 * 分区键）在启动/切换连接时兜底删除。
 */
import { Preferences } from '@capacitor/preferences'
import { reactive } from 'vue'

import { serverPartitionId } from '../core/outbox'

export interface AppSettings {
  serverBase: string
  apiToken: string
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
const LEGACY_GITHUB_TOKEN_KEY = KEY_PREFIX + 'githubToken'
const LEGACY_SESSION_KEY = KEY_PREFIX + 'lastSessionId'
const LAUNCH_TAB_KEY = KEY_PREFIX + 'launchTab'

function normalizeLaunchTab(value: string): LaunchTab {
  return LAUNCH_TABS.some((item) => item.key === value) ? (value as LaunchTab) : 'chat'
}

export const settings = reactive<AppSettings>({
  serverBase: '',
  apiToken: '',
  launchTab: 'chat',
})

function normalizeBase(value: string): string {
  let text = (value ?? '').trim()
  while (text.length > 1 && text.endsWith('/')) text = text.slice(0, -1)
  return text
}

function legacySessionKey(base: string, token: string): string {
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

async function removePreference(key: string): Promise<void> {
  try {
    await Preferences.remove({ key })
  } catch {
    /* 存储不可用或键不存在：无需处理 */
  }
}

/** 旧版曾保存可选的 GitHub 更新令牌；能力已下线，启动时删除该键（不读取）。 */
async function removeLegacyGithubToken(): Promise<void> {
  await removePreference(LEGACY_GITHUB_TOKEN_KEY)
}

/** 单时间线不再保存会话编号：删掉旧版留下的全局键与当前分区键（兜底清理）。 */
async function clearLegacySessionKeys(base: string, token: string): Promise<void> {
  await Promise.all([
    removePreference(LEGACY_SESSION_KEY),
    removePreference(legacySessionKey(base, token)),
  ])
}

export async function loadSettings(): Promise<void> {
  await removeLegacyGithubToken()
  const [serverBase, apiToken, launchTab] = await Promise.all([
    readPreference(KEY_PREFIX + 'serverBase'),
    readPreference(KEY_PREFIX + 'apiToken'),
    readPreference(LAUNCH_TAB_KEY),
  ])
  settings.serverBase = normalizeBase(serverBase)
  settings.apiToken = apiToken
  settings.launchTab = normalizeLaunchTab(launchTab)
  await clearLegacySessionKeys(settings.serverBase, settings.apiToken)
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
  if (patch.launchTab !== undefined) settings.launchTab = normalizeLaunchTab(patch.launchTab)

  const writes: Array<Promise<void>> = []
  if (patch.serverBase !== undefined) {
    writes.push(writePreference(KEY_PREFIX + 'serverBase', settings.serverBase))
  }
  if (patch.apiToken !== undefined) {
    writes.push(writePreference(KEY_PREFIX + 'apiToken', settings.apiToken))
  }
  if (patch.launchTab !== undefined) {
    writes.push(writePreference(LAUNCH_TAB_KEY, settings.launchTab))
  }
  if (connectionChanged) {
    // 分区归属变了：顺手清掉新分区旧版留下的会话编号键
    writes.push(clearLegacySessionKeys(settings.serverBase, settings.apiToken))
  }
  await Promise.all(writes)
}
