/**
 * 安卓端品牌资源持久缓存（brand.json 与头像）。
 *
 * - 缓存主键是后端持久 server_id，而不是域名：不同后端写入不同目录，
 *   切换回来直接复用；server 身份由资源清单返回，并按规范化 base 记入
 *   Preferences，离线启动可据此找回上次的目录与清单。
 * - 文件落在应用私有 Data 目录 resources/<server_id>/<相对路径>；读取时对照
 *   清单 SHA-256 校验，未变化不重新下载，变化则覆盖。
 * - 仅原生平台启用。浏览器 dev、清单取不到且没有上次的清单、任何网络/读写失败都
 *   返回 null，由调用方回退原网络加载，不阻断聊天。
 */
import { Capacitor } from '@capacitor/core'
import { Directory, Filesystem } from '@capacitor/filesystem'
import { Preferences } from '@capacitor/preferences'

import { joinUrl } from './api/client'

export interface BrandResourceCache {
  serverId: string
  /** 读取清单内的文本资源（如 brand.json）；未收录/读取失败返回 null。 */
  readText(path: string): Promise<string | null>
  /** 校验并返回本地图片 Blob URL；未收录/失败返回 null（调用方释放 URL）。 */
  imageUrl(path: string): Promise<string | null>
}

interface ManifestEntry {
  path: string
  url: string
  size: number
  sha256: string
  content_type: string
}

interface ResourceManifest {
  server_id: string
  resources: ManifestEntry[]
}

const SERVER_BY_BASE_KEY = 'mobile.resourceServerByBase'
const MANIFEST_KEY_PREFIX = 'mobile.resourceManifest.'
const CACHE_ROOT = 'resources'
const REQUEST_TIMEOUT_MS = 15000

function safeServerId(value: unknown): string {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value) ? value : ''
}

function normalizeEntry(raw: unknown): ManifestEntry | null {
  if (!raw || typeof raw !== 'object') return null
  const row = raw as Record<string, unknown>
  const path = typeof row.path === 'string' ? row.path : ''
  const sha256 = typeof row.sha256 === 'string' ? row.sha256.toLowerCase() : ''
  if (!path || path.startsWith('/') || path.includes('..') || path.includes('\\') || path.includes('?')) {
    return null
  }
  if (!/^[a-f0-9]{64}$/.test(sha256)) return null
  let url = typeof row.url === 'string' && row.url ? row.url : path
  // 下载地址只接受后端同源相对路径，避免把 Authorization 发到外域。
  if (url.startsWith('/') || url.includes('\\') || url.includes('..') ||
      /^[A-Za-z][A-Za-z0-9+.-]*:/.test(url) || url.startsWith('//')) {
    url = path
  }
  return {
    path,
    url,
    size: typeof row.size === 'number' && row.size >= 0 ? row.size : 0,
    sha256,
    content_type: typeof row.content_type === 'string' ? row.content_type : '',
  }
}

function normalizeManifest(raw: unknown): ResourceManifest | null {
  if (!raw || typeof raw !== 'object') return null
  const row = raw as Record<string, unknown>
  const serverId = safeServerId(row.server_id)
  if (!serverId) return null
  const resources = Array.isArray(row.resources)
    ? row.resources
      .map(normalizeEntry)
      .filter((entry): entry is ManifestEntry => entry !== null)
    : []
  return { server_id: serverId, resources }
}

/** 规范化为清单键：解码百分号转义、去掉查询串与前导斜杠。 */
function normalizeKey(value: string): string {
  if (!value) return ''
  const trimmed = value.trim()
  let decoded = trimmed
  try {
    decoded = decodeURIComponent(trimmed)
  } catch {
    /* 非法转义保留原路径 */
  }
  const key = decoded.split('?')[0].replace(/^\/+/, '')
  if (!key || key.includes('..') || key.includes('\\')) return ''
  return key
}

async function readPreference(key: string): Promise<string> {
  try {
    const { value } = await Preferences.get({ key })
    return value ?? ''
  } catch {
    return ''
  }
}

async function writePreference(key: string, value: string): Promise<void> {
  try {
    await Preferences.set({ key, value })
  } catch {
    /* 存储不可用只影响离线启动，不影响在线缓存 */
  }
}

async function recallServerId(base: string): Promise<string> {
  const raw = await readPreference(SERVER_BY_BASE_KEY)
  if (!raw) return ''
  try {
    const map = JSON.parse(raw) as Record<string, unknown>
    return safeServerId(map?.[base])
  } catch {
    return ''
  }
}

async function rememberServerId(base: string, serverId: string): Promise<void> {
  const map: Record<string, string> = {}
  const raw = await readPreference(SERVER_BY_BASE_KEY)
  if (raw) {
    try {
      const parsed = JSON.parse(raw) as Record<string, unknown>
      if (parsed && typeof parsed === 'object') {
        for (const [key, value] of Object.entries(parsed)) {
          const id = safeServerId(value)
          if (id) map[key] = id
        }
      }
    } catch {
      /* 记录损坏直接重写 */
    }
  }
  if (map[base] === serverId) return
  map[base] = serverId
  await writePreference(SERVER_BY_BASE_KEY, JSON.stringify(map))
}

async function readStoredManifest(serverId: string): Promise<ResourceManifest | null> {
  const raw = await readPreference(MANIFEST_KEY_PREFIX + serverId)
  if (!raw) return null
  try {
    const manifest = normalizeManifest(JSON.parse(raw))
    return manifest?.server_id === serverId ? manifest : null
  } catch {
    return null
  }
}

async function storeManifest(manifest: ResourceManifest): Promise<void> {
  try {
    const key = MANIFEST_KEY_PREFIX + manifest.server_id
    const serialized = JSON.stringify(manifest)
    if (await readPreference(key) === serialized) return
    await writePreference(key, serialized)
  } catch {
    /* 清单过大/存储不可用时只影响离线启动 */
  }
}

function cachePath(serverId: string, relative: string): string {
  return `${CACHE_ROOT}/${serverId}/${relative}`
}

function bytesToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer)
  let binary = ''
  const chunk = 0x8000
  for (let index = 0; index < bytes.length; index += chunk) {
    binary += String.fromCharCode(...bytes.subarray(index, index + chunk))
  }
  return btoa(binary)
}

function base64ToBytes(value: string): ArrayBuffer {
  const binary = atob(value)
  const buffer = new ArrayBuffer(binary.length)
  const bytes = new Uint8Array(buffer)
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index)
  }
  return buffer
}

/** 哈希不可用（旧 WebView）时返回空串，调用方退回仅校验文件大小。 */
async function sha256Hex(buffer: ArrayBuffer): Promise<string> {
  try {
    const digest = await crypto.subtle.digest('SHA-256', buffer)
    return Array.from(new Uint8Array(digest))
      .map((byte) => byte.toString(16).padStart(2, '0'))
      .join('')
  } catch {
    return ''
  }
}

async function fetchWithTimeout(
  url: string,
  init: RequestInit,
  timeoutMs = REQUEST_TIMEOUT_MS,
): Promise<Response> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    return await fetch(url, { ...init, signal: controller.signal })
  } finally {
    clearTimeout(timer)
  }
}

/**
 * 打开当前后端的品牌资源缓存。manifest 成功会刷新并按 server_id 落盘；
 * 网络失败时用上次清单与本地文件离线工作。返回 null 表示调用方应走网络。
 */
export async function openBrandResourceCache(
  baseUrl: string,
  token: string,
  isActive: () => boolean = () => true,
): Promise<BrandResourceCache | null> {
  if (!Capacitor.isNativePlatform()) return null
  const base = baseUrl.trim()
  if (!base) return null

  const headers: Record<string, string> = {}
  if (token) headers.Authorization = `Bearer ${token}`

  let serverId = await recallServerId(base)
  let manifest: ResourceManifest | null = null
  try {
    const response = await fetchWithTimeout(joinUrl(base, 'companion/resources/manifest'), { headers })
    if (!isActive()) return null
    if (response.ok) manifest = normalizeManifest(await response.json())
  } catch {
    /* 离线：下面读取上次清单 */
  }
  if (!isActive()) return null

  if (manifest) {
    serverId = manifest.server_id
    await rememberServerId(base, serverId)
    await storeManifest(manifest)
  } else if (serverId) {
    manifest = await readStoredManifest(serverId)
  }
  if (!manifest || !serverId || manifest.server_id !== serverId) return null

  const entries = new Map<string, ManifestEntry>()
  for (const entry of manifest.resources) {
    if (!entries.has(entry.path)) entries.set(entry.path, entry)
  }

  async function readLocal(entry: ManifestEntry): Promise<ArrayBuffer | null> {
    try {
      const result = await Filesystem.readFile({
        path: cachePath(serverId, entry.path),
        directory: Directory.Data,
      })
      const encoded = typeof result.data === 'string' ? result.data : ''
      if (!encoded) return null
      const buffer = base64ToBytes(encoded)
      if (entry.size > 0 && buffer.byteLength !== entry.size) return null
      const digest = await sha256Hex(buffer)
      if (digest && digest !== entry.sha256) return null
      return buffer
    } catch {
      return null
    }
  }

  async function ensure(entry: ManifestEntry): Promise<ArrayBuffer | null> {
    const local = await readLocal(entry)
    if (local) return local
    if (!isActive()) return null
    try {
      const response = await fetchWithTimeout(joinUrl(base, entry.url), { headers })
      if (!response.ok) return null
      const buffer = await response.arrayBuffer()
      if (entry.size > 0 && buffer.byteLength !== entry.size) return null
      const digest = await sha256Hex(buffer)
      if (digest && digest !== entry.sha256) return null
      if (!isActive()) return null
      try {
        await Filesystem.writeFile({
          path: cachePath(serverId, entry.path),
          data: bytesToBase64(buffer),
          directory: Directory.Data,
          recursive: true,
        })
      } catch {
        /* 写入失败仍可用本次内存数据，下次重新下载 */
      }
      return buffer
    } catch {
      return null
    }
  }

  function entryFor(path: string): ManifestEntry | undefined {
    const key = normalizeKey(path)
    return key ? entries.get(key) : undefined
  }

  return {
    serverId,
    async readText(path: string): Promise<string | null> {
      const entry = entryFor(path)
      if (!entry) return null
      const buffer = await ensure(entry)
      if (!buffer) return null
      try {
        return new TextDecoder('utf-8').decode(buffer)
      } catch {
        return null
      }
    },
    async imageUrl(path: string): Promise<string | null> {
      const entry = entryFor(path)
      if (!entry) return null
      const buffer = await ensure(entry)
      if (!buffer || !isActive()) return null
      try {
        return URL.createObjectURL(new Blob([buffer], {
          type: entry.content_type || 'image/png',
        }))
      } catch {
        return null
      }
    },
  }
}
