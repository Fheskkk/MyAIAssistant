/**
 * 通用形象/品牌资源缓存协调层。
 *
 * 缓存主键是后端持久 server_id，而不是域名、profile id、形象 id 或文件名。
 * Rust 壳负责安全落盘和 SHA-256；本模块只负责清单、连接代次、任务合并和
 * 本地 URL 转换。任何不可用都返回 null，让调用方回退到原网络加载。
 */
import { authHeaders, currentApiBase, joinUrl } from '../api/client'
import { normalizeBase, readActiveProfile } from '../api/base'
import { currentConnectionEpoch } from '../stores/connectionEpoch'

export interface ResourceEntry {
  path: string
  url?: string
  size: number
  sha256: string
  content_type?: string
  avatar_id?: string
  kind?: string
}

interface ResourceManifest {
  server_id: string
  version?: string | number
  resources: ResourceEntry[]
}

interface CachedResource {
  path: string
  sha256: string
  size: number
  local_path: string
  cached: boolean
}

interface TauriCore {
  invoke?: <T>(command: string, args?: Record<string, unknown>) => Promise<T>
  convertFileSrc?: (path: string, protocol?: string) => string
}

export type ResourceCachePhase =
  | 'idle' | 'checking' | 'downloading' | 'ready' | 'offline' | 'error' | 'unsupported'

export interface CacheStatus {
  phase: ResourceCachePhase
  total: number
  cached: number
  downloaded: number
  failed: number
  bytes: number
  message: string
}

export type ResourceScope = 'model' | 'brand' | 'all'

export interface ResourceContext {
  serverId: string
  profileId?: string
  avatarId?: string
  epoch?: number
  scope?: ResourceScope
}

export interface ResourceSyncResult extends Map<string, string> {
  /** False when at least one manifest entry could not be validated/downloaded. */
  complete: boolean
  serverId: string
}

const EMPTY_STATUS: CacheStatus = {
  phase: 'idle', total: 0, cached: 0, downloaded: 0, failed: 0, bytes: 0, message: '',
}

const statusByServer = new Map<string, CacheStatus>()
const readyByServer = new Map<string, Map<string, string>>()
const syncTasks = new Map<string, Promise<ResourceSyncResult | null>>()
const clearGeneration = new Map<string, number>()
const listeners = new Set<(serverId: string, status: CacheStatus) => void>()

export function subscribeResourceCache(
  listener: (serverId: string, status: CacheStatus) => void,
): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function resourceCacheStatus(serverId: string): CacheStatus {
  return statusByServer.get(serverId) ?? { ...EMPTY_STATUS }
}

export function resourceCacheAvailable(): boolean {
  const bridge = core()
  return !!bridge && typeof bridge.invoke === 'function' && typeof bridge.convertFileSrc === 'function'
}

function publish(serverId: string, patch: Partial<CacheStatus>): void {
  const next = { ...(statusByServer.get(serverId) ?? EMPTY_STATUS), ...patch }
  statusByServer.set(serverId, next)
  for (const listener of listeners) listener(serverId, next)
}

function core(): TauriCore | null {
  if (typeof window === 'undefined') return null
  const bridge = (window as unknown as { __TAURI__?: { core?: TauriCore } }).__TAURI__?.core
  if (typeof bridge?.invoke !== 'function' || typeof bridge?.convertFileSrc !== 'function') return null
  return bridge
}

function safeServerId(value: unknown): string {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value) ? value : ''
}

function normalizeEntry(raw: unknown): ResourceEntry | null {
  if (!raw || typeof raw !== 'object') return null
  const row = raw as Record<string, unknown>
  const path = typeof row.path === 'string' ? row.path : ''
  const sha256 = typeof row.sha256 === 'string' ? row.sha256.toLowerCase() : ''
  if (!path || !/^[a-f0-9]{64}$/.test(sha256)) return null
  if (path.startsWith('/') || path.includes('..') || path.includes('\\') || path.includes('?')) return null
  return {
    path,
    sha256,
    size: typeof row.size === 'number' && row.size >= 0 ? row.size : 0,
    url: typeof row.url === 'string' ? row.url : undefined,
    content_type: typeof row.content_type === 'string' ? row.content_type : undefined,
    avatar_id: typeof row.avatar_id === 'string' ? row.avatar_id : undefined,
    kind: typeof row.kind === 'string' ? row.kind : undefined,
  }
}

function storedServerForBase(baseUrl: string): string {
  try {
    const profile = readActiveProfile()
    if (!profile || normalizeBase(profile.base_url) !== normalizeBase(baseUrl)) return ''
    return safeServerId(profile.server_id)
  } catch {
    return ''
  }
}

/**
 * 读取后端身份。离线时可使用当前档案此前验证过的 server_id，但必须确认
 * 档案 base 未变化；身份请求迟到或连接已切换时返回空串。
 */
export async function detectServerId(): Promise<string> {
  const epoch = currentConnectionEpoch()
  const baseUrl = currentApiBase()
  // 安全存储水合是异步的；动态导入避免 resourceCache ↔ connection 静态环。
  try {
    const connection = await import('../stores/connection')
    await connection.ensureConnectionProfiles()
  } catch {
    /* 无壳/测试环境继续使用当前运行时 token */
  }
  if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return ''
  const fallback = storedServerForBase(baseUrl)
  const headers = authHeaders()
  try {
    const response = await fetch(joinUrl(baseUrl, 'identity'), { headers })
    if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return ''
    if (!response.ok) return fallback
    const data = await response.json() as { server_id?: unknown }
    return safeServerId(data.server_id) || fallback
  } catch {
    return epoch === currentConnectionEpoch() && baseUrl === currentApiBase() ? fallback : ''
  }
}

function entryInScope(entry: ResourceEntry, avatarId: string, scope: ResourceScope): boolean {
  if (scope === 'all') return true
  if (scope === 'brand') {
    return entry.kind === 'brand' || entry.kind === 'avatar'
      || (!entry.avatar_id && /-头像\.png$/i.test(entry.path))
  }
  return !entry.avatar_id || (!!avatarId && entry.avatar_id === avatarId)
}

function readOfflineManifest(serverId: string): ResourceManifest | null {
  try {
    const raw = localStorage.getItem(`assistant.resourceManifest.${serverId}`)
    if (!raw) return null
    const parsed = JSON.parse(raw) as ResourceManifest
    return safeServerId(parsed?.server_id) === serverId && Array.isArray(parsed.resources)
      ? parsed
      : null
  } catch {
    return null
  }
}

function readTokenForCache(headers?: Record<string, string>): string {
  return headers?.Authorization?.replace(/^Bearer\s+/i, '') ?? ''
}

function taskKey(context: ResourceContext, epoch: number, scope: ResourceScope): string {
  return [epoch, context.serverId, context.avatarId ?? '', scope].join(':')
}

/**
 * 同步当前作用域资源。相同连接代次、server、形象和作用域的并发调用共享
 * 任务；清单中的每个文件先做本地 SHA-256 校验，未变化不会发起 GET。
 */
export function syncResourceCache(
  context: ResourceContext,
): Promise<ResourceSyncResult | null> {
  const serverId = safeServerId(context.serverId)
  const bridge = core()
  if (!serverId || !bridge) return Promise.resolve(null)
  const epoch = context.epoch ?? currentConnectionEpoch()
  const scope = context.scope ?? 'model'
  const avatarId = context.avatarId ?? ''
  const key = taskKey(context, epoch, scope)
  const existing = syncTasks.get(key)
  if (existing) return existing

  const baseUrl = currentApiBase()
  // Capture this profile's token before any await. Downloading through Rust
  // must never pair old base_url with a newly switched profile's token.
  const manifestHeaders = authHeaders()
  const cacheToken = readTokenForCache(manifestHeaders)
  const generation = clearGeneration.get(serverId) ?? 0
  const task = (async (): Promise<ResourceSyncResult | null> => {
    const checkingMessage = scope === 'brand' ? '正在检查品牌与头像资源…' : '正在检查模型资源…'
    publish(serverId, {
      phase: 'checking', total: 0, cached: 0, downloaded: 0, failed: 0, bytes: 0,
      message: checkingMessage,
    })
    let manifest: ResourceManifest
    let offline = false
    try {
      const response = await fetch(joinUrl(baseUrl, 'companion/resources/manifest'), {
        headers: manifestHeaders,
      })
      if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
      if (response.status === 404) {
        publish(serverId, { phase: 'unsupported', message: '后端不支持资源缓存，继续使用网络加载' })
        return null
      }
      if (!response.ok) throw new Error(`manifest_http_${response.status}`)
      manifest = await response.json() as ResourceManifest
      try {
        localStorage.setItem(`assistant.resourceManifest.${serverId}`, JSON.stringify(manifest))
      } catch {
        /* 离线清单只是优化，存储不可用不影响在线同步 */
      }
    } catch {
      if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
      offline = true
      const cachedManifest = readOfflineManifest(serverId)
      if (!cachedManifest) {
        publish(serverId, { phase: 'error', message: '资源清单不可用，继续使用网络加载' })
        return null
      }
      manifest = cachedManifest
    }
    if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
    if (generation !== (clearGeneration.get(serverId) ?? 0)) return null
    if (safeServerId(manifest.server_id) !== serverId) {
      publish(serverId, { phase: 'error', message: '后端身份已变化，请刷新连接身份后重试' })
      return null
    }

    const entries = (manifest.resources ?? [])
      .map(normalizeEntry)
      .filter((entry): entry is ResourceEntry => !!entry)
      .filter((entry) => entryInScope(entry, avatarId, scope))
    const local = new Map<string, string>()
    let cached = 0
    let downloaded = 0
    let failed = 0
    let bytes = 0
    publish(serverId, {
      phase: 'checking', total: entries.length, cached: 0, downloaded: 0, failed: 0, bytes: 0,
      message: `正在核对 ${entries.length} 个本地资源…`,
    })

    const queue = [...entries]
    const workerCount = Math.min(3, queue.length)
    const workers = Array.from({ length: workerCount }, async () => {
      while (queue.length) {
        const entry = queue.shift()
        if (!entry || epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return
        try {
          let resource = await bridge.invoke!<CachedResource | null>('resource_cache_stat', {
            serverId, path: entry.path, sha256: entry.sha256, size: entry.size || null,
          })
          if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return
          if (generation !== (clearGeneration.get(serverId) ?? 0)) return
          if (!resource) {
            if (offline) {
              failed += 1
              continue
            }
            publish(serverId, {
              phase: 'downloading',
              message: `正在下载 ${entry.path.split('/').pop() ?? '资源'}…`,
            })
            resource = await bridge.invoke!<CachedResource>('resource_cache_ensure', {
              serverId,
              baseUrl,
              token: cacheToken,
              resource: {
                path: entry.path,
                url: entry.url ?? entry.path,
                sha256: entry.sha256,
                size: entry.size || null,
              },
            })
            downloaded += 1
            if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return
            if (generation !== (clearGeneration.get(serverId) ?? 0)) return
          } else {
            cached += 1
          }
          if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return
          bytes += resource.size
          const url = bridge.convertFileSrc!(resource.local_path)
          local.set(entry.path, url)
          if (entry.url) local.set(entry.url.replace(/^\/+/, ''), url)
          publish(serverId, { cached, downloaded, failed, bytes })
        } catch {
          failed += 1
        }
      }
    })
    await Promise.all(workers)
    if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
    if (generation !== (clearGeneration.get(serverId) ?? 0)) return null

    const complete = failed === 0 && local.size >= entries.length
    const previous = readyByServer.get(serverId) ?? new Map<string, string>()
    for (const [path, url] of local) previous.set(path, url)
    if (local.size) readyByServer.set(serverId, previous)

    let phase: CacheStatus['phase'] = 'ready'
    let message = '资源均为最新'
    if (failed || !complete) {
      phase = offline ? 'offline' : 'error'
      message = `${failed || entries.length - local.size} 个资源不可用，将回退网络加载`
    } else if (offline) {
      phase = 'offline'
      message = '离线：使用已缓存资源'
    } else if (downloaded) {
      message = `已更新 ${downloaded} 个资源，${cached} 个未变化`
    } else if (entries.length) {
      message = `${cached} 个资源均为最新，无需重复下载`
    }
    publish(serverId, {
      phase, total: entries.length, cached, downloaded, failed, bytes, message,
    })
    const result = local as ResourceSyncResult
    result.complete = complete
    result.serverId = serverId
    return result
  })().finally(() => { syncTasks.delete(key) })

  syncTasks.set(key, task)
  return task
}

export function cachedResourceUrl(serverId: string, resourcePath: string): string {
  const normalized = resourcePath.replace(/^\/+/, '')
  return readyByServer.get(serverId)?.get(normalized) ?? ''
}

export async function resourceCacheUsage(serverId: string): Promise<number | null> {
  const bridge = core()
  const id = safeServerId(serverId)
  if (!bridge || !id) return null
  try {
    return await bridge.invoke!<number>('resource_cache_usage', { serverId: id })
  } catch {
    return null
  }
}

/** 只清理指定后端分区；其它 server 的文件、URL 和清单不受影响。 */
export async function clearResourceCache(serverId: string): Promise<boolean> {
  const bridge = core()
  const id = safeServerId(serverId)
  if (!bridge || !id) return false
  try {
    // Invalidate late results before deleting files; an older sync task must
    // not repopulate the in-memory index after this clear completes.
    const nextGeneration = (clearGeneration.get(id) ?? 0) + 1
    clearGeneration.set(id, nextGeneration)
    await bridge.invoke!<void>('resource_cache_clear', { serverId: id })
    readyByServer.delete(id)
    statusByServer.delete(id)
    try { localStorage.removeItem(`assistant.resourceManifest.${id}`) } catch { /* ignore */ }
    publish(id, { ...EMPTY_STATUS, phase: 'idle', message: '已清理当前后端缓存' })
    return true
  } catch {
    return false
  }
}

export function formatResourceBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 MB'
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
  return `${Math.max(0.1, bytes / (1024 * 1024)).toFixed(1)} MB`
}

export function resetResourceCacheForTests(): void {
  statusByServer.clear()
  readyByServer.clear()
  syncTasks.clear()
  listeners.clear()
}
