/**
 * stores/updater —— 更新状态机（启动静默检查 / 托盘手动三态 / 确认安装）。
 *
 * - 状态来源 = 壳侧 Rust 的 updater-status 事件 + updater_get_status 命令；
 *   本 store 不直接发 HTTP、不碰 Tauri 专属包（bridge 读 window.__TAURI__ 全局桥）。
 * - 启动静默检查（manual=false）的 checking/up-to-date/failed 一律不进 UI；
 *   available 永远展示（发现新版是用户需要知道的事实）。手动检查三态必须展示。
 * - 取消 = 内存内 dismissedVersion 登记，本次运行不再提示该版本；下次启动
 *   静默检查重新提示。手动检查会清空登记。
 * - Tauri 是唯一正式前端；测试环境 bridge 缺席时事件/命令返回 null，横幅零渲染。
 */
import { computed, reactive } from 'vue'
import {
  clearUpdaterToken as clearUpdaterTokenBridge,
  readUpdaterInfo,
  readUpdaterStatus,
  requestUpdateCheck,
  requestUpdateInstall,
  saveUpdaterToken as saveUpdaterTokenBridge,
  subscribeUpdaterStatus,
  type UpdaterInfoPayload,
  type UpdaterPhase,
  type UpdaterStatusPayload,
} from '../updater/bridge'

export interface UpdaterViewState {
  available: boolean
  phase: UpdaterPhase
  manual: boolean
  version: string
  notes: string
  error: string
  downloaded: number
  total: number
  dismissedVersion: string
  currentVersion: string
  tokenConfigured: boolean
  tokenPath: string
}

export const updater = reactive<UpdaterViewState>({
  available: false,
  phase: 'idle',
  manual: false,
  version: '',
  notes: '',
  error: '',
  downloaded: 0,
  total: 0,
  dismissedVersion: '',
  currentVersion: '',
  tokenConfigured: false,
  tokenPath: '',
})

function applyInfo(info: UpdaterInfoPayload): void {
  updater.currentVersion = info.currentVersion
  updater.tokenConfigured = info.tokenConfigured
  updater.tokenPath = info.tokenPath
}

export async function loadUpdaterInfo(): Promise<void> {
  const info = await readUpdaterInfo()
  if (info) applyInfo(info)
}

/** 保存可选的 GitHub 只读令牌（用于提高 API 限额）；成功后立即重新检查一次。 */
export async function saveUpdaterToken(token: string): Promise<string> {
  try {
    const info = await saveUpdaterTokenBridge(token)
    if (info) applyInfo(info)
    return ''
  } catch (e) {
    return e instanceof Error ? e.message : '保存更新令牌失败'
  }
}

export async function clearUpdaterToken(): Promise<string> {
  try {
    const info = await clearUpdaterTokenBridge()
    if (info) applyInfo(info)
    return ''
  } catch (e) {
    return e instanceof Error ? e.message : '清除更新令牌失败'
  }
}

let listening = false
let unsubscribe: (() => void) | null = null
let manualPending = false

function applyStatus(status: UpdaterStatusPayload): void {
  if (!updater.available) return
  if (status.phase === 'available') {
    const version = status.version ?? ''
    manualPending = false
    if (!version || version === updater.dismissedVersion) {
      updater.phase = 'idle'
      updater.manual = false
      return
    }
    updater.phase = 'available'
    updater.manual = status.manual
    updater.version = version
    updater.notes = status.notes ?? ''
    updater.error = ''
    updater.downloaded = 0
    updater.total = 0
    return
  }
  updater.phase = status.phase
  updater.manual = status.manual || (manualPending && status.phase === 'checking')
  updater.error = status.error ?? ''
  updater.downloaded = status.downloaded ?? 0
  updater.total = status.total ?? 0
  if (status.version) updater.version = status.version
  if (status.notes) updater.notes = status.notes
  if (status.phase !== 'checking') manualPending = false
}

export const updaterBannerVisible = computed<boolean>(() => {
  if (!updater.available) return false
  switch (updater.phase) {
    case 'available':
      return updater.version !== '' && updater.version !== updater.dismissedVersion
    case 'checking':
      return updater.manual
    case 'downloading':
    case 'installing':
      return true
    case 'up-to-date':
    case 'failed':
      return updater.manual
    default:
      return false
  }
})

export const updaterProgress = computed<number | null>(() => {
  if (!updater.total || updater.total <= 0) return null
  const pct = Math.round((updater.downloaded / updater.total) * 100)
  return Math.min(100, Math.max(0, pct))
})

export async function initUpdater(): Promise<void> {
  if (listening) return
  listening = true
  updater.available = true
  unsubscribe = await subscribeUpdaterStatus(applyStatus)
  await loadUpdaterInfo()
  const current = await readUpdaterStatus()
  if (current) applyStatus(current)
}

export function disposeUpdater(): void {
  unsubscribe?.()
  unsubscribe = null
  listening = false
  manualPending = false
}

/** 托盘/前端手动检查：三态（已最新/发现新版/检查失败）必须展示。 */
export async function manualUpdateCheck(): Promise<void> {
  if (!updater.available) return
  manualPending = true
  updater.dismissedVersion = ''
  updater.phase = 'checking'
  updater.manual = true
  updater.error = ''
  const status = await requestUpdateCheck()
  if (status) {
    applyStatus(status)
    return
  }
  applyStatus({
    phase: 'failed',
    manual: true,
    version: null,
    notes: null,
    error: '更新服务不可用',
    downloaded: null,
    total: null,
  })
}

/** 用户确认后下载安装；成功时 Windows 侧会退出并重启，不返回。 */
export async function installPendingUpdate(): Promise<void> {
  if (!updater.available) return
  updater.phase = 'downloading'
  updater.manual = true
  updater.error = ''
  updater.downloaded = 0
  updater.total = 0
  try {
    await requestUpdateInstall()
  } catch (e) {
    updater.phase = 'failed'
    updater.manual = true
    updater.error = e instanceof Error ? e.message : '安装更新失败'
  }
}

export function dismissUpdater(): void {
  if (updater.phase === 'available' && updater.version) {
    updater.dismissedVersion = updater.version
  }
  updater.phase = 'idle'
  updater.manual = false
}
