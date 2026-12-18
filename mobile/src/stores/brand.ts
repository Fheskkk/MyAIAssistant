/**
 * 对话品牌与头像：优先 brand.json 里后端签发的角色头像，其次当前形象的头像。
 * 原生端优先读取按 server_id 分区的本地资源缓存；未命中或平台不支持时通过
 * Authorization 拉取并转为内存 Blob URL，避免把令牌放进 <img> URL。
 * 连接切换用代次隔离；任何失败都回退内置 AI 图或文字，不阻断聊天。
 */
import { reactive } from 'vue'

import { joinUrl } from '../api/client'
import { openBrandResourceCache, type BrandResourceCache } from '../resourceCache'
import { settings } from './settings'
import fallbackAiAvatarUrl from '../assets/ai-avatar.png'

interface BrandInfo {
  ai_name: string
  user_name: string
  app_title: string
  ai_avatar_url?: string
  user_avatar_url?: string
}

interface CompanionConfig {
  ai_name?: unknown
  display_name?: unknown
  avatar_url?: unknown
}

const FALLBACK: BrandInfo = { ai_name: 'zero', user_name: '用户', app_title: 'zero' }

export const brand = reactive<BrandInfo>({ ...FALLBACK })
export const avatars = reactive<{ ai: string; user: string }>({
  ai: fallbackAiAvatarUrl,
  user: '',
})

let generation = 0
let loadedBase = ''
let objectUrls: string[] = []

function pickName(value: unknown, fallback: string): string {
  return typeof value === 'string' && value.trim() ? value.trim() : fallback
}

function active(current: number, base: string): boolean {
  return current === generation && base === settings.serverBase
}

async function fetchJson(path: string, base: string, current: number): Promise<unknown> {
  try {
    const token = settings.apiToken.trim()
    const response = await fetch(joinUrl(base, path), {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    })
    if (!active(current, base) || !response.ok) return null
    return await response.json()
  } catch {
    return null
  }
}

async function fetchImageUrl(path: string, base: string, current: number): Promise<string> {
  if (!path || !active(current, base) || /^[a-z][a-z0-9+.-]*:/i.test(path) ||
      path.startsWith('//') || path.includes('\\')) return ''
  try {
    const token = settings.apiToken.trim()
    const url = joinUrl(base, path)
    if (new URL(url).origin !== new URL(base).origin) return ''
    const response = await fetch(url, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    })
    if (!active(current, base) || !response.ok) return ''
    const blob = await response.blob()
    if (!active(current, base) || !blob.type.startsWith('image/')) return ''
    const objectUrl = URL.createObjectURL(blob)
    if (!active(current, base)) {
      URL.revokeObjectURL(objectUrl)
      return ''
    }
    objectUrls.push(objectUrl)
    return objectUrl
  } catch {
    return ''
  }
}

function releaseObjectUrls(): void {
  for (const url of objectUrls) URL.revokeObjectURL(url)
  objectUrls = []
}

function parseBrandDocument(text: string | null): Record<string, unknown> | null {
  if (!text) return null
  try {
    const data: unknown = JSON.parse(text)
    return data && typeof data === 'object' && !Array.isArray(data)
      ? data as Record<string, unknown>
      : null
  } catch {
    return null
  }
}

/**
 * 头像优先取本地缓存（按 server_id 分区，返回 Blob URL）；未命中时回退带令牌
 * 网络拉取。迟到的缓存结果在连接切换后直接丢弃并释放。
 */
async function resolveImage(
  path: string,
  cache: BrandResourceCache | null,
  base: string,
  current: number,
): Promise<string> {
  if (!path || !active(current, base)) return ''
  if (cache) {
    const local = await cache.imageUrl(path)
    if (local) {
      if (!active(current, base)) {
        URL.revokeObjectURL(local)
        return ''
      }
      objectUrls.push(local)
      return local
    }
  }
  return fetchImageUrl(path, base, current)
}

export async function loadBrand(): Promise<void> {
  const current = ++generation
  const base = settings.serverBase
  const serverChanged = base !== loadedBase
  loadedBase = base
  if (serverChanged) {
    releaseObjectUrls()
    Object.assign(brand, FALLBACK)
    avatars.ai = fallbackAiAvatarUrl
    avatars.user = ''
  }
  if (!base) return
  const previousUrls = new Set(objectUrls)
  // 形象配置与缓存清单并行：清单慢/不可达时不拖慢名称与文字回退。
  const companionPromise = fetchJson('companion/config', base, current)

  let cache: BrandResourceCache | null = null
  try {
    cache = await openBrandResourceCache(
      base, settings.apiToken.trim(), () => active(current, base),
    )
  } catch {
    cache = null
  }
  if (!active(current, base)) return

  let brandData: Record<string, unknown> | null = null
  if (cache) {
    brandData = parseBrandDocument(await cache.readText('brand.json'))
    if (!active(current, base)) return
  }

  let companion: CompanionConfig | null = null
  const [companionResult, brandResult] = await Promise.allSettled([
    companionPromise,
    brandData ? Promise.resolve(brandData) : fetchJson('brand.json', base, current),
  ])
  if (!active(current, base)) return
  if (companionResult.status === 'fulfilled' && companionResult.value &&
      typeof companionResult.value === 'object') {
    companion = companionResult.value as CompanionConfig
  }
  if (brandResult.status === 'fulfilled' && brandResult.value &&
      typeof brandResult.value === 'object') {
    brandData = brandResult.value as Record<string, unknown>
  }

  const brandAiName = pickName(brandData?.ai_name, FALLBACK.ai_name)
  brand.ai_name = pickName(companion?.ai_name,
    pickName(companion?.display_name, brandAiName))
  brand.user_name = pickName(brandData?.user_name, FALLBACK.user_name)
  brand.app_title = pickName(brandData?.app_title, FALLBACK.app_title)

  const companionAvatar = typeof companion?.avatar_url === 'string' ? companion.avatar_url : ''
  const brandAiPath = typeof brandData?.ai_avatar_url === 'string' ? brandData.ai_avatar_url : ''
  const brandUserPath = typeof brandData?.user_avatar_url === 'string' ? brandData.user_avatar_url : ''
  const [brandAi, user] = await Promise.all([
    resolveImage(brandAiPath, cache, base, current),
    resolveImage(brandUserPath, cache, base, current),
  ])
  const ai = brandAi || await resolveImage(companionAvatar, cache, base, current)
  if (!active(current, base)) return
  avatars.ai = ai || fallbackAiAvatarUrl
  avatars.user = user
  for (const url of previousUrls) URL.revokeObjectURL(url)
  objectUrls = objectUrls.filter((url) => !previousUrls.has(url))
}
