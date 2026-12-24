/**
 * stores/connection ——前端运行时连接面（多后端档案 / 桌面-only）。
 *
 * - 档案元数据（id/name/base_url/server_id/credential_ref/last_used）存
 *   localStorage；访问令牌只经 desktop/secureStore 进系统安全存储，模块内仅
 *   保留运行时缓存。base_url 必须是 http(s) 绝对地址。
 * - 切换档案：递增 connectionEpoch → abort 在途 apiRequest → 关闭全部 WS →
 *   停止语音播放 → 重置按 `profile_id:server_id` 作用域隔离的草稿/临时态 →
 *   水合新令牌 → 探测 `/identity` 回填 server_id。
 * - 草稿/临时状态隔离走 stores/scopedState（键由 api/base.currentProfileScope
 *   派生）；连接历史零上传，Live2D 形象/模型目录留在各自后端，不做跨档案同步。
 * - token 不进 localStorage/URL 历史/日志/错误文案（探测/身份请求只放头）。
 */
import { computed, ref } from 'vue'
import {
  abortAllRequests,
  currentApiBase,
  joinUrl,
} from '../api/client'
import {
  LS_CONNECTION_REVISION,
  clearRuntimeApiToken,
  credentialRefFor,
  currentProfileScope,
  normalizeBase,
  readActiveProfileId,
  readStoredApiToken,
  readStoredProfiles,
  setRuntimeApiToken,
  writeActiveProfileId,
  writeConnectionRevision,
  writeStoredProfiles,
  type ConnectionProfileMeta,
} from '../api/base'
import { connectionEpoch } from './connectionEpoch'
import {
  deleteConnectionToken,
  getConnectionToken,
  saveConnectionToken,
} from '../desktop/secureStore'
import { closeAllStreams } from '../ws/stream'
import { stopVoicePlayback } from './voice'
import { runProfileResetHandlers } from './profileActivity'
import { clearScopedStateForProfile, resetScopedTemporaryState } from './scopedState'
import { clearAuthAppError } from './app-error'

export { connectionEpoch }

export type ConnectionProfile = ConnectionProfileMeta

// ── 档案状态（模块单例；App/设置页/测试共用） ───────────────────────────────

/** 全部连接档案（localStorage 元数据镜像；token 不在此）。 */
export const profiles = ref<ConnectionProfile[]>([])
/** 当前档案 id（'' = 尚未选择）。 */
export const activeProfileId = ref('')
/** 档案与当前令牌水合完成。 */
export const profilesReady = ref(false)
/** 档案/安全存储错误（用户可读；不含 token）。 */
export const connectionProfileError = ref('')
/** server_id 探测错误（不阻断对话；设置页展示）。 */
export const connectionIdentityError = ref('')

export const activeProfile = computed<ConnectionProfile | null>(
  () => profiles.value.find((profile) => profile.id === activeProfileId.value) ?? null,
)

/** 当前档案的后端持久身份（未探测 = ''）。 */
export const serverId = computed<string>(() => activeProfile.value?.server_id ?? '')

/** 当前作用域键 `profile_id:server_id`（草稿/临时状态隔离面）。 */
export const profileScope = computed<string>(() => {
  const profile = activeProfile.value
  return profile ? `${profile.id}:${profile.server_id}` : ':'
})

// ── 连接状态 ────────────────────────────────────────────────────────────────

export type ConnectionState =
  | 'configured'
  | 'unconfigured'
  | 'checking'
  | 'connected'
  | 'auth-failed'
  | 'unreachable'

export const connectionState = ref<ConnectionState>('unconfigured')

export function markConnectionAuthFailed(): void {
  connectionState.value = 'auth-failed'
}

// ── 档案初始化 ───────────────────────────────────────────────────────────────

let initPromise: Promise<void> | null = null

function generateProfileId(): string {
  const cryptoApi = typeof crypto !== 'undefined' ? crypto : null
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') {
    return `prf_${cryptoApi.randomUUID()}`
  }
  return `prf_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`
}

function nowIso(): string {
  return new Date().toISOString()
}

function errorMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : '未知错误'
}

/** 动态导入资源缓存模块，避免 stores/connection ↔ companion/resourceCache 静态环。 */
async function clearProfileResourceCache(profileId: string): Promise<boolean> {
  try {
    const { clearResourceCache } = await import('../companion/resourceCache')
    return await clearResourceCache(profileId)
  } catch {
    return false
  }
}

function persistProfiles(): void {
  writeStoredProfiles(profiles.value)
}

function persistActive(): void {
  writeActiveProfileId(activeProfileId.value)
}

function loadProfilesIntoState(): void {
  const stored = readStoredProfiles()
  profiles.value = stored.map((profile) => ({ ...profile }))
  let active = readActiveProfileId()
  if (!profiles.value.some((profile) => profile.id === active)) {
    active = profiles.value[0]?.id ?? ''
  }
  activeProfileId.value = active
  if (active) persistActive()
}

async function hydrateActiveToken(): Promise<void> {
  const profile = activeProfile.value
  if (!profile) {
    setRuntimeApiToken('')
    return
  }
  try {
    const token = await getConnectionToken(profile.id)
    // 水合在途时档案已切换：旧令牌不得覆盖新档案缓存。
    if (activeProfile.value?.id === profile.id) setRuntimeApiToken(token ?? '')
  } catch (error) {
    // 安全存储失败时显式报错，不把令牌写入 localStorage。
    if (activeProfile.value?.id === profile.id) {
      setRuntimeApiToken('')
      connectionProfileError.value =
        `无法从系统安全存储读取令牌：${errorMessage(error)}`
    }
  }
}

/** 令牌水合闸门：水合在途时，ensure 调用者（含 apiRequest）必须等令牌落缓存。 */
let tokenHydration: Promise<void> | null = null

function startTokenHydration(): Promise<void> {
  const run = hydrateActiveToken().finally(() => {
    if (tokenHydration === run) tokenHydration = null
  })
  tokenHydration = run
  return run
}

/** 幂等初始化：读取档案 → 水合当前令牌。任何失败不抛给 UI。 */
export function ensureConnectionProfiles(): Promise<void> {
  if (initPromise) return initPromise
  // 档案已就绪但令牌仍在安全存储水合中：等闸门关闭，杜绝启动首屏裸发请求。
  if (profilesReady.value) return tokenHydration ?? Promise.resolve()
  initPromise = (async () => {
    loadProfilesIntoState()
    if (activeProfile.value) {
      connectionState.value = 'configured'
      await startTokenHydration()
    } else {
      setRuntimeApiToken('')
    }
    // 必须在水合完成后才标记就绪，否则并发请求会读到空令牌 → HTTP 401。
    profilesReady.value = true
  })().finally(() => {
    initPromise = null
  })
  return initPromise
}

// ── 档案 CRUD ───────────────────────────────────────────────────────────────

export interface ProfileInput {
  name: string
  baseUrl: string
  /** 留空 = 不修改/不设置（编辑时保留原令牌）。 */
  token?: string
}

/** 连接探测/身份读取的请求超时：后端无响应时按超时失败，不无限停在「检测中」。 */
export const PROBE_TIMEOUT_MS = 5000

async function fetchWithTimeout(
  url: string,
  init: RequestInit = {},
  timeoutMs = PROBE_TIMEOUT_MS,
): Promise<Response> {
  const controller = new AbortController()
  let timer: ReturnType<typeof setTimeout> | undefined
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      controller.abort()
      reject(new Error(`请求超时（${Math.round(timeoutMs / 1000)} 秒内没有响应）`))
    }, timeoutMs)
  })
  try {
    return await Promise.race([
      fetch(url, { ...init, signal: controller.signal }),
      timeout,
    ])
  } finally {
    if (timer !== undefined) clearTimeout(timer)
  }
}

const ADDRESS_VALID_RE = /^https?:\/\//i

function validateBaseInput(baseUrl: string): string {
  const normalized = normalizeBase(baseUrl)
  if (!normalized) {
    throw new Error('服务器地址不能为空：桌面客户端需要 http:// 或 https:// 地址')
  }
  if (!ADDRESS_VALID_RE.test(normalized)) {
    throw new Error('服务器地址无效：须以 http:// 或 https:// 开头')
  }
  return normalized
}

export async function addProfile(input: ProfileInput): Promise<ConnectionProfile> {
  await ensureConnectionProfiles()
  const baseUrl = validateBaseInput(input.baseUrl)
  const name = (input.name || '').trim() || `连接 ${profiles.value.length + 1}`
  const id = generateProfileId()
  const profile: ConnectionProfile = {
    id,
    name,
    base_url: baseUrl,
    server_id: '',
    last_used: nowIso(),
    credential_ref: credentialRefFor(id),
  }
  profiles.value = [...profiles.value, profile]
  persistProfiles()
  if (!activeProfileId.value) {
    activeProfileId.value = profile.id
    persistActive()
    setRuntimeApiToken('')
    writeConnectionRevision()
  }
  if (input.token && input.token.trim()) {
    try {
      await saveConnectionToken(profile.id, input.token.trim())
      if (activeProfileId.value === profile.id) setRuntimeApiToken(input.token.trim())
    } catch (error) {
      connectionProfileError.value = `保存访问令牌失败：${errorMessage(error)}`
    }
  }
  if (baseUrl || profile.id === activeProfileId.value) {
    try {
      await refreshProfileServerId(profile.id)
    } catch {
      /* 身份探测失败不阻断档案创建；设置页展示错误 */
    }
  }
  return profile
}

export async function updateProfile(
  profileId: string,
  patch: Partial<ProfileInput>,
): Promise<ConnectionProfile> {
  await ensureConnectionProfiles()
  const index = profiles.value.findIndex((profile) => profile.id === profileId)
  if (index < 0) throw new Error('连接档案不存在')
  const current = profiles.value[index]
  const baseUrl = patch.baseUrl !== undefined
    ? validateBaseInput(patch.baseUrl)
    : current.base_url
  const baseChanged = baseUrl !== current.base_url
  const next: ConnectionProfile = {
    ...current,
    name: patch.name !== undefined && patch.name.trim() ? patch.name.trim() : current.name,
    base_url: baseUrl,
    server_id: baseChanged ? '' : current.server_id,
    last_used: nowIso(),
  }
  const copy = [...profiles.value]
  copy[index] = next
  profiles.value = copy
  persistProfiles()

  // 修改当前档案地址 = 换后端；旧 WS/语音/HTTP 必须立即作废。
  if (baseChanged && profileId === activeProfileId.value) {
    cancelProfileActivity()
    resetScopedTemporaryState()
    connectionState.value = 'configured'
    connectionProfileError.value = ''
    connectionIdentityError.value = ''
    writeConnectionRevision()
  }
  if (baseChanged) {
    // 换后端后旧后端的本机资源缓存不能留给新后端（也避免旧文件残留）。
    const cleared = await clearProfileResourceCache(profileId)
    if (!cleared) {
      connectionProfileError.value = '旧后端的本地缓存清理失败；可在连接页清理当前连接缓存后重试'
    }
  }

  if (patch.token !== undefined && patch.token.trim()) {
    try {
      await saveConnectionToken(profileId, patch.token.trim())
      if (profileId === activeProfileId.value) setRuntimeApiToken(patch.token.trim())
    } catch (error) {
      connectionProfileError.value = `保存访问令牌失败：${errorMessage(error)}`
    }
  }
  if (baseChanged && (baseUrl || profileId === activeProfileId.value)) {
    try {
      await refreshProfileServerId(profileId)
    } catch {
      /* 同上 */
    }
  }
  return next
}

export async function deleteProfile(profileId: string): Promise<void> {
  await ensureConnectionProfiles()
  const target = profiles.value.find((profile) => profile.id === profileId)
  if (!target) return
  const wasActive = profileId === activeProfileId.value
  if (wasActive) cancelProfileActivity()

  // 先清本机数据；任一步失败都不移除档案，让用户可在弹窗里重试（避免留下孤儿令牌/缓存）。
  try {
    const cleared = await clearProfileResourceCache(profileId)
    if (!cleared) throw new Error('清理失败')
  } catch (error) {
    const message = `删除连接本地数据失败：清理本机模型与头像缓存失败：${errorMessage(error)}`
    connectionProfileError.value = message
    throw new Error(message)
  }
  clearScopedStateForProfile(profileId)
  try {
    await deleteConnectionToken(profileId)
  } catch (error) {
    const message = `删除连接本地数据失败：删除安全存储令牌失败：${errorMessage(error)}`
    connectionProfileError.value = message
    throw new Error(message)
  }
  connectionProfileError.value = ''

  const remaining = profiles.value.filter((profile) => profile.id !== profileId)
  profiles.value = remaining
  persistProfiles()

  if (!wasActive) return
  activeProfileId.value = ''
  persistActive()
  clearRuntimeApiToken()
  if (remaining.length) {
    await switchProfile(remaining[0].id)
  } else {
    setRuntimeApiToken('')
    resetScopedTemporaryState()
    connectionState.value = 'unconfigured'
    writeConnectionRevision()
  }
}

/** 取消当前档案的全部在途活动（切换/删除共用）。 */
export function cancelProfileActivity(): void {
  connectionEpoch.value += 1
  abortAllRequests()
  closeAllStreams()
  stopVoicePlayback()
  runProfileResetHandlers()
  clearAuthAppError()
}

export async function switchProfile(profileId: string): Promise<void> {
  await ensureConnectionProfiles()
  const target = profiles.value.find((profile) => profile.id === profileId)
  if (!target) throw new Error('连接档案不存在')
  if (profileId === activeProfileId.value) {
    try {
      await refreshProfileServerId(profileId)
    } catch {
      /* 已选档案重复切换 = 仅刷新身份 */
    }
    return
  }

  cancelProfileActivity()
  activeProfileId.value = profileId
  target.last_used = nowIso()
  profiles.value = [...profiles.value]
  persistProfiles()
  persistActive()
  writeConnectionRevision()
  resetScopedTemporaryState()
  connectionState.value = 'configured'
  connectionProfileError.value = ''
  connectionIdentityError.value = ''
  await startTokenHydration()
  try {
    await refreshProfileServerId(profileId)
  } catch (error) {
    connectionIdentityError.value = `无法读取后端身份：${errorMessage(error)}`
  }
}

// ── 身份/连接探测（显式档案 base+token，不切当前档案） ─────────────────────

async function tokenForProfile(profileId: string): Promise<string> {
  if (profileId === activeProfileId.value) {
    const cached = readStoredApiToken()
    if (cached) return cached
  }
  try {
    return (await getConnectionToken(profileId)) ?? ''
  } catch {
    return profileId === activeProfileId.value ? readStoredApiToken() : ''
  }
}

/** GET /identity：回填并持久化档案的 server_id（token 只放请求头）。 */
export async function refreshProfileServerId(profileId: string): Promise<string> {
  await ensureConnectionProfiles()
  const profile = profiles.value.find((item) => item.id === profileId)
  if (!profile) throw new Error('连接档案不存在')
  const token = await tokenForProfile(profileId)
  const headers: Record<string, string> = {}
  if (token) headers.Authorization = `Bearer ${token}`
  const url = joinUrl(profile.base_url, 'identity')
  const response = await fetchWithTimeout(
    url, { headers: Object.keys(headers).length ? headers : undefined })
  if (!response.ok) throw new Error(`身份端点 HTTP ${response.status}`)
  const payload = (await response.json()) as { server_id?: unknown }
  const id = typeof payload?.server_id === 'string' ? payload.server_id : ''
  if (!id) throw new Error('身份端点响应缺 server_id')
  const current = profiles.value.find((item) => item.id === profileId)
  if (current) {
    current.server_id = id
    current.last_used = nowIso()
    profiles.value = [...profiles.value]
    persistProfiles()
  }
  return id
}

export async function refreshActiveProfileIdentity(): Promise<string> {
  await ensureConnectionProfiles()
  if (!activeProfileId.value) return ''
  return refreshProfileServerId(activeProfileId.value)
}

export type ProbeResult = 'connected' | 'auth-failed' | 'unreachable'

/** 连接测试结果：result 之外带上 HTTP 状态与原因（只含状态/服务端文案，不含令牌）。 */
export interface ProbeReport {
  result: ProbeResult
  /** 有 HTTP 响应时的状态码；纯网络错误时缺席。 */
  status?: number
  /** 可读原因：服务端 error/detail 或网络错误；成功时为后端标识补充。 */
  reason?: string
  /** 有 HTTP 响应，但状态与文案表明是代理/网关连不上上游后端（如 Vite 代理 500）。 */
  upstreamUnreachable?: boolean
}

/** 代理层错误文案特征：Vite dev proxy / 常见网关与 Node 网络错误。 */
const UPSTREAM_ERROR_RE =
  /error occurred while trying to proxy|proxy error|econnrefused|econnreset|ehostunreach|enotfound|etimedout|socket hang up/i

interface ProbeBody {
  /** 服务端 detail/error 文案；非 JSON 时为截断后的原文；空体为空串。 */
  reason: string
  /** 响应体是 JSON（含空对象）。 */
  json: boolean
  /** 响应体为空。 */
  empty: boolean
  /** JSON 里带非空 detail/error 文案。 */
  hasDetail: boolean
}

/**
 * 上游不可达判定：HTTP 响应来自代理/网关，而不是后端本身。
 * - 5xx 且文案命中代理/网络错误特征；
 * - 5xx 且响应体为空或非 JSON、没有后端 detail（Vite 代理失败实测就是
 *   HTTP 500 + 空 text/plain，旧分支按 502/504 判断会漏）；
 * - 502/504 且没有服务端说明（网关没拿到上游响应）。
 * 后端自己的 5xx（JSON 带 detail/error，或 JSON 空对象）仍按「后端返回错误」
 * 展示，避免误判。
 */
function looksLikeUpstreamFailure(status: number, body: ProbeBody): boolean {
  if (status < 500) return false
  if (UPSTREAM_ERROR_RE.test(body.reason)) return true
  if (body.empty || !body.json) return !body.hasDetail
  return (status === 502 || status === 504) && !body.hasDetail
}

async function readProbeBody(response: Response): Promise<ProbeBody> {
  try {
    const text = (await response.text()).slice(0, 300)
    if (!text) return { reason: '', json: false, empty: true, hasDetail: false }
    try {
      const body = JSON.parse(text) as { detail?: unknown; error?: unknown }
      for (const value of [body?.detail, body?.error]) {
        if (typeof value === 'string' && value.trim()) {
          return { reason: value.trim(), json: true, empty: false, hasDetail: true }
        }
      }
      return { reason: '', json: true, empty: false, hasDetail: false }
    } catch {
      /* 非 JSON 体：原样截断返回，便于用户判断（如网关 HTML） */
      return { reason: text.trim(), json: false, empty: false, hasDetail: false }
    }
  } catch {
    return { reason: '', json: false, empty: true, hasDetail: false }
  }
}

/** 测试指定档案连接：GET /config（2xx/401/其余），不切换当前档案。
 *  返回 result + HTTP 状态 + 原因，设置页据此显示「成功/失败原因」。 */
export async function probeProfile(profileId: string): Promise<ProbeReport> {
  await ensureConnectionProfiles()
  const profile = profiles.value.find((item) => item.id === profileId)
  if (!profile) return { result: 'unreachable', reason: '连接档案不存在（可能已被删除）' }
  const token = await tokenForProfile(profileId)
  const headers: Record<string, string> = {}
  if (token) headers.Authorization = `Bearer ${token}`
  try {
    const response = await fetchWithTimeout(joinUrl(profile.base_url, 'config'), {
      headers: Object.keys(headers).length ? headers : undefined,
    })
    if (response.ok) return { result: 'connected', status: response.status }
    const body = await readProbeBody(response)
    if (looksLikeUpstreamFailure(response.status, body)) {
      return {
        result: 'unreachable',
        status: response.status,
        reason: body.reason || undefined,
        upstreamUnreachable: true,
      }
    }
    return {
      result: response.status === 401 ? 'auth-failed' : 'unreachable',
      status: response.status,
      reason: body.reason || undefined,
    }
  } catch (error) {
    return {
      result: 'unreachable',
      reason: error instanceof Error && error.message
        ? `网络错误：${error.message}`
        : '网络错误：无法建立连接',
    }
  }
}

// ── 连接探活（overlay 语音可用性） ──────────────────────────────────────────

let probeChain: Promise<unknown> = Promise.resolve()

function doProbe(): Promise<ProbeResult> {
  let url: string
  try {
    url = joinUrl(currentApiBase(), 'config')
  } catch {
    connectionState.value = 'unconfigured'
    return Promise.resolve('unreachable')
  }
  const headers: Record<string, string> = {}
  const token = readStoredApiToken()
  if (token) headers.Authorization = `Bearer ${token}`
  return fetchWithTimeout(url, {
    headers: Object.keys(headers).length ? headers : undefined,
  })
    .then((response) => {
      if (response.ok) {
        connectionState.value = 'connected'
        clearAuthAppError()
        return 'connected'
      }
      if (response.status === 401) {
        markConnectionAuthFailed()
        return 'auth-failed'
      }
      connectionState.value = 'unreachable'
      return 'unreachable'
    })
    .catch(() => {
      connectionState.value = 'unreachable'
      return 'unreachable'
    })
}

export async function probeConnection(): Promise<ProbeResult> {
  await ensureConnectionProfiles()
  connectionState.value = 'checking'
  const run = probeChain.then(doProbe)
  probeChain = run.catch(() => undefined)
  return run
}

/** 测试专用：复位模块内存态（localStorage 由测试自行清理）。 */
export function __resetConnectionProfilesForTests(): void {
  profiles.value = []
  activeProfileId.value = ''
  profilesReady.value = false
  connectionEpoch.value = 0
  connectionProfileError.value = ''
  connectionIdentityError.value = ''
  connectionState.value = 'unconfigured'
  initPromise = null
  probeChain = Promise.resolve()
  clearRuntimeApiToken()
  abortAllRequests()
  closeAllStreams()
}

/** 当前作用域（调试/测试用；与 scopedState 同源）。 */
export function currentScope(): string {
  return currentProfileScope()
}

/**
 * 其他窗口（主窗/overlay）切换或改址后，本窗口取消旧活动并重载当前档案。
 * storage 事件只触达其他窗口，故不会形成广播回环。
 */
async function handleExternalConnectionChange(): Promise<void> {
  cancelProfileActivity()
  profilesReady.value = false
  initPromise = null
  await ensureConnectionProfiles()
  resetScopedTemporaryState()
  connectionProfileError.value = ''
  connectionIdentityError.value = ''
  connectionState.value = activeProfile.value ? 'configured' : 'unconfigured'
  if (activeProfile.value) {
    try {
      await refreshProfileServerId(activeProfile.value.id)
    } catch (error) {
      connectionIdentityError.value = `无法读取后端身份：${errorMessage(error)}`
    }
  }
}

if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event: StorageEvent) => {
    if (event.key !== LS_CONNECTION_REVISION) return
    void handleExternalConnectionChange()
  })
}
