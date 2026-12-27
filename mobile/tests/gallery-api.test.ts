/**
 * 安卓端图库 API 封装：未整理筛选、搜索分页参数、缩略图取流路径。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  settings: { serverBase: 'http://127.0.0.1:8800', apiToken: 'secret-token' },
}))

vi.mock('../src/stores/settings', () => ({ settings: mocks.settings }))

import { loadAssetUrl, loadGalleryThumbUrl, resetAssetCache } from '../src/api/assets'
import { listGalleryItems, searchGalleryItems, updateGalleryItem } from '../src/api/gallery'

const fetchMock = vi.fn()
vi.stubGlobal('fetch', fetchMock)

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function lastCall(): { url: URL; init: RequestInit } {
  const call = fetchMock.mock.calls.at(-1) as [RequestInfo | URL, RequestInit]
  return { url: new URL(String(call[0])), init: call[1] || {} }
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.settings.serverBase = 'http://127.0.0.1:8800'
  mocks.settings.apiToken = 'secret-token'
  resetAssetCache()
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    value: vi.fn(() => 'blob:gallery-thumb'),
  })
  Object.defineProperty(URL, 'revokeObjectURL', {
    configurable: true,
    value: vi.fn(),
  })
})

describe('图库条目与搜索参数', () => {
  it('修改备注走 PATCH .../items/{doc_id} 并完整提交长备注文本', async () => {
    const longNote = '朵朵在公园'.repeat(600) // 3000 字，超过旧的 2000 字限制
    fetchMock.mockResolvedValue(jsonResponse({
      doc_id: 'kdoc_1', asset_id: 'a1', note: longNote,
    }))

    const item = await updateGalleryItem('kdoc_1', { note: longNote })

    const { url, init } = lastCall()
    expect(url.pathname).toBe('/knowledge/libraries/gallery/items/kdoc_1')
    expect(init.method).toBe('PATCH')
    expect(String(init.body)).toContain('朵朵在公园')
    expect(item.note).toBe(longNote)
    expect('caption_preview' in item).toBe(false)
  })
  it('未整理筛选序列化为 unfiled=1，且不带 album_id', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ items: [], next_cursor: null, count: 0 }))

    await listGalleryItems('gallery', { unfiled: true, tag: '海', limit: 60 })

    const { url, init } = lastCall()
    expect(url.pathname).toBe('/knowledge/libraries/gallery/items')
    expect(url.searchParams.get('unfiled')).toBe('1')
    expect(url.searchParams.get('album_id')).toBeNull()
    expect(url.searchParams.get('tag')).toBe('海')
    expect(url.searchParams.get('limit')).toBe('60')
    expect(init.method).toBe('GET')
  })

  it('搜索把 q/limit/cursor/album/tag/unfiled 交给服务端并保留 total/next_cursor', async () => {
    fetchMock.mockResolvedValue(jsonResponse({
      query: '海', items: [], count: 0, total: 7, next_cursor: 'next_2',
    }))

    const page = await searchGalleryItems('gallery', '海', {
      limit: 60,
      cursor: 'cur_1',
      album_id: 'alb_1',
      tag: '风景',
      unfiled: false,
    })

    const { url, init } = lastCall()
    expect(url.pathname).toBe('/knowledge/libraries/gallery/search')
    expect(url.searchParams.get('q')).toBe('海')
    expect(url.searchParams.get('limit')).toBe('60')
    expect(url.searchParams.get('cursor')).toBe('cur_1')
    expect(url.searchParams.get('album_id')).toBe('alb_1')
    expect(url.searchParams.get('tag')).toBe('风景')
    expect(url.searchParams.get('unfiled')).toBeNull()
    expect(init.method).toBe('GET')
    expect(page.total).toBe(7)
    expect(page.next_cursor).toBe('next_2')
  })

  it('搜索 unfiled=true 时序列化为 1，调用方省略 album_id', async () => {
    fetchMock.mockResolvedValue(jsonResponse({
      query: '海', items: [], count: 0, total: 0, next_cursor: null,
    }))

    await searchGalleryItems('gallery', '海', { unfiled: true })

    const { url } = lastCall()
    expect(url.searchParams.get('unfiled')).toBe('1')
    expect(url.searchParams.get('album_id')).toBeNull()
  })
})

describe('图库缩略图取流', () => {
  it('带认证头取 thumbnail 端点图片字节并转 Blob URL，二次命中缓存', async () => {
    fetchMock.mockResolvedValue(new Response(new Uint8Array([255, 216, 255, 1]), {
      status: 200,
      headers: { 'Content-Type': 'image/jpeg' },
    }))

    const first = await loadGalleryThumbUrl('kdoc_1')
    const second = await loadGalleryThumbUrl('kdoc_1')

    expect(first).toBe('blob:gallery-thumb')
    expect(second).toBe('blob:gallery-thumb')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const { url, init } = lastCall()
    expect(url.pathname).toBe('/knowledge/libraries/gallery/items/kdoc_1/thumbnail')
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer secret-token')
  })

  it('缩略图与原图分开缓存，原图仍走 /assets/{id}', async () => {
    fetchMock.mockImplementation(async () => new Response(new Uint8Array([1, 2, 3]), {
      status: 200,
      headers: { 'Content-Type': 'image/jpeg' },
    }))

    await loadGalleryThumbUrl('kdoc_same')
    const originalCall = fetchMock.mock.calls.length
    await loadAssetUrl('ast_same')
    const assetUrl = new URL(String(fetchMock.mock.calls.at(-1)?.[0]))

    expect(assetUrl.pathname).toBe('/assets/ast_same')
    expect(originalCall).toBe(1)
    // 再取缩略图不会误用原图缓存
    await loadGalleryThumbUrl('kdoc_same')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('缩略图请求失败返回 null（界面显示占位），不抛出', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ error: 'item_not_found', detail: '条目不存在' }, 404))

    await expect(loadGalleryThumbUrl('kdoc_missing')).resolves.toBeNull()
  })
})
