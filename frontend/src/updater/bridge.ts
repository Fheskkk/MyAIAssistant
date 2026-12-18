/**
 * updater/bridge ——壳能力适配面：只读 window.__TAURI__ 全局桥，
 * 零 Tauri 专属包依赖（视图层零分叉的延续）。测试环境无全局桥时
 * 全部降级为 null/空操作——更新面缺席不拖累既有功能。
 */
export type UpdaterPhase =
  | 'idle'
  | 'checking'
  | 'available'
  | 'up-to-date'
  | 'downloading'
  | 'installing'
  | 'failed'

export interface UpdaterStatusPayload {
  phase: UpdaterPhase
  manual: boolean
  version: string | null
  notes: string | null
  error: string | null
  downloaded: number | null
  total: number | null
}

export interface UpdaterInfoPayload {
  currentVersion: string
  tokenConfigured: boolean
  tokenPath: string
}

interface TauriGlobal {
  core?: {
    invoke?: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>
  }
  event?: {
    listen?: <T>(event: string, handler: (event: { payload: T }) => void) => Promise<() => void>
  }
}

const PHASES: ReadonlySet<string> = new Set([
  'idle',
  'checking',
  'available',
  'up-to-date',
  'downloading',
  'installing',
  'failed',
])

function globalBridge(): TauriGlobal | null {
  const w = window as unknown as { __TAURI__?: TauriGlobal }
  return w.__TAURI__ ?? null
}

function normalize(value: unknown): UpdaterStatusPayload | null {
  if (typeof value !== 'object' || value === null) return null
  const raw = value as Record<string, unknown>
  const phase = String(raw.phase ?? '')
  if (!PHASES.has(phase)) return null
  const text = (v: unknown): string | null => (typeof v === 'string' && v ? v : null)
  const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)
  return {
    phase: phase as UpdaterPhase,
    manual: raw.manual === true,
    version: text(raw.version),
    notes: text(raw.notes),
    error: text(raw.error),
    downloaded: num(raw.downloaded),
    total: num(raw.total),
  }
}

function normalizeInfo(value: unknown): UpdaterInfoPayload | null {
  if (typeof value !== 'object' || value === null) return null
  const raw = value as Record<string, unknown>
  return {
    currentVersion: typeof raw.current_version === 'string' ? raw.current_version : '',
    tokenConfigured: raw.token_configured === true,
    tokenPath: typeof raw.token_path === 'string' ? raw.token_path : '',
  }
}

export async function readUpdaterInfo(): Promise<UpdaterInfoPayload | null> {
  const invoke = globalBridge()?.core?.invoke
  if (typeof invoke !== 'function') return null
  try {
    return normalizeInfo(await invoke('updater_info'))
  } catch {
    return null
  }
}

export async function saveUpdaterToken(token: string): Promise<UpdaterInfoPayload | null> {
  const invoke = globalBridge()?.core?.invoke
  if (typeof invoke !== 'function') throw new Error('更新能力不可用')
  return normalizeInfo(await invoke('updater_set_token', { token }))
}

export async function clearUpdaterToken(): Promise<UpdaterInfoPayload | null> {
  const invoke = globalBridge()?.core?.invoke
  if (typeof invoke !== 'function') throw new Error('更新能力不可用')
  return normalizeInfo(await invoke('updater_clear_token'))
}

export async function readUpdaterStatus(): Promise<UpdaterStatusPayload | null> {
  const invoke = globalBridge()?.core?.invoke
  if (typeof invoke !== 'function') return null
  try {
    return normalize(await invoke('updater_get_status'))
  } catch {
    return null
  }
}

export async function requestUpdateCheck(): Promise<UpdaterStatusPayload | null> {
  const invoke = globalBridge()?.core?.invoke
  if (typeof invoke !== 'function') return null
  try {
    return normalize(await invoke('updater_check'))
  } catch {
    return null
  }
}

export async function requestUpdateInstall(): Promise<void> {
  const invoke = globalBridge()?.core?.invoke
  if (typeof invoke !== 'function') throw new Error('更新能力不可用')
  await invoke('updater_install')
}

export async function subscribeUpdaterStatus(
  handler: (payload: UpdaterStatusPayload) => void,
): Promise<(() => void) | null> {
  const listen = globalBridge()?.event?.listen
  if (typeof listen !== 'function') return null
  try {
    return await listen('updater-status', (event) => {
      const payload = normalize(event.payload)
      if (payload) handler(payload)
    })
  } catch {
    return null
  }
}
