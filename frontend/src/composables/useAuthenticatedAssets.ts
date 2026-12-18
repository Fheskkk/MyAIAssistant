/**
 * 认证资产加载（图片/原图预览共用）。
 *
 * Tauri 客户端里后端地址不是页面同源，裸 `/assets/{id}` 会落到壳自身；
 * 且资产读面需要 Authorization。这里照语音消息的做法：带认证头 fetch →
 * Blob → object URL，组件只用 Blob 地址渲染。缓存按原始 URL 复用，
 * 切换连接档案时统一清空并释放。
 */
import { ref } from 'vue'
import { authHeaders, noteUnauthorized } from '../api/client'

const cache = new Map<string, string>()
const inflight = new Map<string, Promise<string>>()

/** 原图预览层当前地址（空 = 未打开）。 */
export const assetPreviewUrl = ref('')

function isHttpUrl(url: string): boolean {
  return /^https?:\/\//i.test(url)
}

export function cachedAssetUrl(url: string): string {
  return cache.get(url) ?? ''
}

/** 取认证后的可渲染地址：非 http(s)（本地 asset://、blob:）原样返回。
 *  失败时回退原地址（静态资源可能本就免认证），不阻塞页面。 */
export async function loadAssetUrl(url: string): Promise<string> {
  if (!url) return ''
  if (!isHttpUrl(url)) return url
  const hit = cache.get(url)
  if (hit) return hit
  const pending = inflight.get(url)
  if (pending) return pending
  const task = (async () => {
    try {
      const response = await fetch(url, { headers: authHeaders() })
      noteUnauthorized(response)
      if (!response.ok) return url
      const blob = await response.blob()
      if (typeof URL.createObjectURL !== 'function') return url
      const objectUrl = URL.createObjectURL(blob)
      cache.set(url, objectUrl)
      return objectUrl
    } catch {
      return url
    } finally {
      inflight.delete(url)
    }
  })()
  inflight.set(url, task)
  return task
}

export async function openAssetPreview(url: string): Promise<void> {
  const resolved = await loadAssetUrl(url)
  if (resolved) assetPreviewUrl.value = resolved
}

export function closeAssetPreview(): void {
  assetPreviewUrl.value = ''
}

/** 切换连接档案时调用：释放上一后端的 Blob 地址。 */
export function clearAssetCache(): void {
  for (const url of cache.values()) {
    if (url.startsWith('blob:')) {
      try {
        URL.revokeObjectURL(url)
      } catch {
        /* 撤销失败容忍 */
      }
    }
  }
  cache.clear()
  inflight.clear()
  closeAssetPreview()
}
