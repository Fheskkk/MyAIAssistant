/**
 * 通用形象/品牌资源缓存协调层。
 *
 * 缓存主键是连接档案 id（profileId）：每个连接档案拥有独立分区，不同档案
 * 即使指向同一个后端也不共用；删除连接时连同分区与清单一并清理。服务端
 * 清单里的持久 server_id 用于校验清单确实属于当前连接指向的后端，防止换
 * 后端后误用旧内容。Rust 壳负责安全落盘和 SHA-256；本模块只负责清单、连接
 * 代次、任务合并和本地 URL 转换。任何不可用都返回 null，让调用方回退到原
 * 网络加载。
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
  /** 连接档案 id：本地缓存分区的唯一归属。 */
  profileId: string
  /** 后端持久身份：用于校验服务端清单属于该连接指向的后端。 */
  serverId: string
  avatarId?: string
  epoch?: number
  scope?: ResourceScope
}

export interface ResourceTarget {
  profileId: string
  serverId: string
}

export interface ResourceSyncResult extends Map<string, string> {
  /** False when at least one manifest entry could not be validated/downloaded. */
  complete: boolean
  serverId: string
}

const EMPTY_STATUS: CacheStatus = {
  phase: 'idle', total: 0, cached: 0, downloaded: 0, failed: 0, bytes: 0, message: '',
}

const statusByProfile = new Map<string, CacheStatus>()
const readyByProfile = new Map<string, Map<string, string>>()
const syncTasks = new Map<string, Promise<ResourceSyncResult | null>>()
const clearGeneration = new Map<string, number>()
const listeners = new Set<(profileId: string, status: CacheStatus) => void>()

export function subscribeResourceCache(
  listener: (profileId: string, status: CacheStatus) => void,
): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function resourceCacheStatus(profileId: string): CacheStatus {
  return statusByProfile.get(profileId) ?? { ...EMPTY_STATUS }
}

export function resourceCacheAvailable(): boolean {
  const bridge = core()
  return !!bridge && typeof bridge.invoke === 'function' && typeof bridge.convertFileSrc === 'function'
}

function publish(profileId: string, patch: Partial<CacheStatus>): void {
  const next = { ...(statusByProfile.get(profileId) ?? EMPTY_STATUS), ...patch }
  statusByProfile.set(profileId, next)
  for (const listener of listeners) listener(profileId, next)
}

function core(): TauriCore | null {
  if (typeof window === 'undefined') return null
  const bridge = (window as unknown as { __TAURI__?: { core?: TauriCore } }).__TAURI__?.core
  if (typeof bridge?.invoke !== 'function' || typeof bridge?.convertFileSrc !== 'function') return null
  return bridge
}

function safeId(value: unknown): string {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value) ? value : ''
}

function manifestStorageKey(profileId: string): string {
  return `assistant.resourceManifest.${profileId}`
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
    return safeId(profile.server_id)
  } catch {
    return ''
  }
}

/**
 * 解析当前连接档案的缓存归属与后端身份。离线时可使用当前档案此前验证过的
 * server_id，但必须确认档案 base 未变化；身份请求迟到或连接已切换时返回 null。
 */
export async function detectResourceTarget(): Promise<ResourceTarget | null> {
  const epoch = currentConnectionEpoch()
  const baseUrl = currentApiBase()
  // 安全存储水合是异步的；动态导入避免 resourceCache ↔ connection 静态环。
  try {
    const connection = await import('../stores/connection')
    await connection.ensureConnectionProfiles()
  } catch {
    /* 无壳/测试环境继续使用当前运行时 token */
  }
  if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
  const profileId = safeId(readActiveProfile()?.id)
  if (!profileId) return null
  const fallback = storedServerForBase(baseUrl)
  const headers = authHeaders()
  try {
    const response = await fetch(joinUrl(baseUrl, 'identity'), { headers })
    if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
    if (!response.ok) return fallback ? { profileId, serverId: fallback } : null
    const data = await response.json() as { server_id?: unknown }
    const serverId = safeId(data.server_id) || fallback
    return serverId ? { profileId, serverId } : null
  } catch {
    if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase() || !fallback) return null
    return { profileId, serverId: fallback }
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

function readOfflineManifest(profileId: string, serverId: string): ResourceManifest | null {
  try {
    const raw = localStorage.getItem(manifestStorageKey(profileId))
    if (!raw) return null
    const parsed = JSON.parse(raw) as ResourceManifest
    return safeId(parsed?.server_id) === serverId && Array.isArray(parsed.resources)
      ? parsed
      : null
  } catch {
    return null
  }
}

function readTokenForCache(headers?: Record<string, string>): string {
  return headers?.Authorization?.replace(/^Bearer\s+/i, '') ?? ''
}

function taskKey(context: ResourceContext, profileId: string, serverId: string,
  epoch: number, scope: ResourceScope): string {
  return [epoch, profileId, serverId, context.avatarId ?? '', scope].join(':')
}

/**
 * 同步当前连接档案的资源分区。相同连接代次、档案、后端、形象和作用域的并发
 * 调用共享任务；清单中的每个文件先做本地 SHA-256 校验，未变化不会发起 GET。
 */
export function syncResourceCache(
  context: ResourceContext,
): Promise<ResourceSyncResult | null> {
  const profileId = safeId(context.profileId)
  const serverId = safeId(context.serverId)
  const bridge = core()
  if (!profileId || !serverId || !bridge) return Promise.resolve(null)
  const epoch = context.epoch ?? currentConnectionEpoch()
  const scope = context.scope ?? 'model'
  const avatarId = context.avatarId ?? ''
  const key = taskKey(context, profileId, serverId, epoch, scope)
  const existing = syncTasks.get(key)
  if (existing) return existing

  const baseUrl = currentApiBase()
  // Capture this profile's token before any await. Downloading through Rust
  // must never pair old base_url with a newly switched profile's token.
  const manifestHeaders = authHeaders()
  const cacheToken = readTokenForCache(manifestHeaders)
  const generation = clearGeneration.get(profileId) ?? 0
  const task = (async (): Promise<ResourceSyncResult | null> => {
    const checkingMessage = scope === 'brand' ? '正在检查品牌与头像资源…' : '正在检查模型资源…'
    publish(profileId, {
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
        publish(profileId, { phase: 'unsupported', message: '后端不支持资源缓存，继续使用网络加载' })
        return null
      }
      if (!response.ok) throw new Error(`manifest_http_${response.status}`)
      manifest = await response.json() as ResourceManifest
    } catch {
      if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
      offline = true
      const cachedManifest = readOfflineManifest(profileId, serverId)
      if (!cachedManifest) {
        publish(profileId, { phase: 'error', message: '资源清单不可用，继续使用网络加载' })
        return null
      }
      manifest = cachedManifest
    }
    if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
    if (generation !== (clearGeneration.get(profileId) ?? 0)) return null
    if (safeId(manifest.server_id) !== serverId) {
      publish(profileId, { phase: 'error', message: '后端身份已变化，请刷新连接身份后重试' })
      return null
    }
    if (!offline) {
      try {
        localStorage.setItem(manifestStorageKey(profileId), JSON.stringify(manifest))
      } catch {
        /* 离线清单只是优化，存储不可用不影响在线同步 */
      }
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
    publish(profileId, {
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
            profileId, path: entry.path, sha256: entry.sha256, size: entry.size || null,
          })
          if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return
          if (generation !== (clearGeneration.get(profileId) ?? 0)) return
          if (!resource) {
            if (offline) {
              failed += 1
              continue
            }
            publish(profileId, {
              phase: 'downloading',
              message: `正在下载 ${entry.path.split('/').pop() ?? '资源'}…`,
            })
            resource = await bridge.invoke!<CachedResource>('resource_cache_ensure', {
              profileId,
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
            if (generation !== (clearGeneration.get(profileId) ?? 0)) return
          } else {
            cached += 1
          }
          if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return
          bytes += resource.size
          const url = bridge.convertFileSrc!(resource.local_path)
          local.set(entry.path, url)
          if (entry.url) local.set(entry.url.replace(/^\/+/, ''), url)
          publish(profileId, { cached, downloaded, failed, bytes })
        } catch {
          failed += 1
        }
      }
    })
    await Promise.all(workers)
    if (epoch !== currentConnectionEpoch() || baseUrl !== currentApiBase()) return null
    if (generation !== (clearGeneration.get(profileId) ?? 0)) return null

    const complete = failed === 0 && local.size >= entries.length
    const previous = readyByProfile.get(profileId) ?? new Map<string, string>()
    for (const [path, url] of local) previous.set(path, url)
    if (local.size) readyByProfile.set(profileId, previous)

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
    publish(profileId, {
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

export function cachedResourceUrl(profileId: string, resourcePath: string): string {
  const normalized = resourcePath.replace(/^\/+/, '')
  return readyByProfile.get(profileId)?.get(normalized) ?? ''
}

export async function resourceCacheUsage(profileId: string): Promise<number | null> {
  const bridge = core()
  const id = safeId(profileId)
  if (!bridge || !id) return null
  try {
    return await bridge.invoke!<number>('resource_cache_usage', { profileId: id })
  } catch {
    return null
  }
}

/**
 * 只清理指定连接档案的分区；其它档案的文件、URL 和清单不受影响。
 * 桌面壳不可用（例如测试环境无缓存目录）时仍清掉本机清单并视为成功。
 */
export async function clearResourceCache(profileId: string): Promise<boolean> {
  const id = safeId(profileId)
  if (!id) return false
  // Invalidate late results before deleting files; an older sync task must
  // not repopulate the in-memory index after this clear completes.
  const nextGeneration = (clearGeneration.get(id) ?? 0) + 1
  clearGeneration.set(id, nextGeneration)
  const bridge = core()
  if (bridge) {
    try {
      await bridge.invoke!<void>('resource_cache_clear', { profileId: id })
    } catch {
      return false
    }
  }
  readyByProfile.delete(id)
  statusByProfile.delete(id)
  try { localStorage.removeItem(manifestStorageKey(id)) } catch { /* ignore */ }
  publish(id, { ...EMPTY_STATUS, phase: 'idle', message: '已清理当前连接缓存' })
  return true
}

export function formatResourceBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 MB'
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
  return `${Math.max(0.1, bytes / (1024 * 1024)).toFixed(1)} MB`
}

export function resetResourceCacheForTests(): void {
  statusByProfile.clear()
  readyByProfile.clear()
  syncTasks.clear()
  clearGeneration.clear()
  listeners.clear()
}
