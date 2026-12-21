/**
 * api/assets ——消息附件（图片/语音）的带令牌取流与播放。
 *
 * GET /assets/{ast_id} 需要 Bearer；<img>/<audio> 不能自定义请求头，
 * 因此先 fetch 成 Blob 再转对象 URL。缓存只在当前服务器分区内有效：
 * 切换连接（reloadAll）时释放全部对象 URL，迟到的旧响应直接丢弃。
 */
import { ref } from 'vue'

import { joinUrl } from './client'
import { settings } from '../stores/settings'

const objectUrls = new Map<string, string>()
const inFlight = new Map<string, Promise<string | null>>()
let generation = 0
let activeBase = ''

/** 当前正在播放的资产 id（空串 = 没有播放）。语音条据此切换播放/暂停图标。 */
export const playingAssetId = ref('')

let activeAudio: HTMLAudioElement | null = null

function stopActiveAudio(): void {
  const audio = activeAudio
  activeAudio = null
  playingAssetId.value = ''
  if (!audio) return
  try {
    audio.pause()
  } catch {
    /* 已结束/未开始 */
  }
}

function releaseAll(): void {
  for (const url of objectUrls.values()) {
    try {
      URL.revokeObjectURL(url)
    } catch {
      /* 旧 WebView 容忍 */
    }
  }
  objectUrls.clear()
  inFlight.clear()
}

/** 切换服务器/重连配置后调用：旧资产 URL 不能跨服务器复用。 */
export function resetAssetCache(): void {
  generation += 1
  activeBase = settings.serverBase
  stopActiveAudio()
  releaseAll()
}

/** 带 Authorization 取任意受保护图片路径 → Blob URL（缓存键与请求路径分离）。 */
async function loadAuthedBlobUrl(cacheKey: string, path: string): Promise<string | null> {
  if (!cacheKey || !path) return null
  const base = settings.serverBase
  if (!base) return null
  if (base !== activeBase) resetAssetCache()

  const cached = objectUrls.get(cacheKey)
  if (cached) return cached
  const pending = inFlight.get(cacheKey)
  if (pending) return pending

  const current = generation
  const request = (async (): Promise<string | null> => {
    try {
      const token = settings.apiToken.trim()
      const response = await fetch(joinUrl(base, path), {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      })
      if (!response.ok) return null
      const blob = await response.blob()
      if (current !== generation || base !== settings.serverBase) return null
      const url = URL.createObjectURL(blob)
      objectUrls.set(cacheKey, url)
      return url
    } catch {
      return null
    } finally {
      inFlight.delete(cacheKey)
    }
  })()
  inFlight.set(cacheKey, request)
  return request
}

/** 取附件 Blob URL（带 Authorization）；失败返回 null，由调用方降级展示。 */
export async function loadAssetUrl(assetId: string): Promise<string | null> {
  if (!assetId) return null
  return loadAuthedBlobUrl(
    `asset:${assetId}`, `assets/${encodeURIComponent(assetId)}`)
}

/** 最近删除图库条目的预览图（后端从回收目录读原件并校验鉴权）；失败返回 null。 */
export async function loadTrashThumbnailUrl(
  libraryId: string,
  docId: string,
): Promise<string | null> {
  if (!libraryId || !docId) return null
  const key = `trash:${libraryId}:${docId}`
  return loadAuthedBlobUrl(
    key,
    `knowledge/libraries/${encodeURIComponent(libraryId)}/trash/${encodeURIComponent(docId)}/thumbnail`,
  )
}

/**
 * 取图库条目缩略图 Blob URL（服务端切图并缓存；直接返回图片字节，不再 302 到原图）。
 * 失败返回 null，由调用方显示占位。
 */
export async function loadGalleryThumbUrl(
  docId: string,
  libraryId = 'gallery',
): Promise<string | null> {
  if (!docId) return null
  return loadAuthedBlobUrl(
    `thumb:${libraryId}:${docId}`,
    `knowledge/libraries/${encodeURIComponent(libraryId)}/items/`
      + `${encodeURIComponent(docId)}/thumbnail`,
  )
}

/** 点击语音条：同一资产再点一次 = 暂停；换一条 = 抢占上一条。 */
export async function playAsset(assetId: string): Promise<boolean> {
  if (!assetId) return false
  if (playingAssetId.value === assetId) {
    stopActiveAudio()
    return true
  }
  const url = await loadAssetUrl(assetId)
  if (!url) return false
  stopActiveAudio()
  try {
    const audio = new Audio(url)
    activeAudio = audio
    playingAssetId.value = assetId
    audio.addEventListener('ended', () => {
      if (activeAudio === audio) {
        activeAudio = null
        playingAssetId.value = ''
      }
    })
    await audio.play()
    return true
  } catch {
    stopActiveAudio()
    return false
  }
}
