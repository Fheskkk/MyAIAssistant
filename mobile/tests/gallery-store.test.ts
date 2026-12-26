import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 图库 store 的关键口径：
 * - 导入逐张失败可见、可单独重试；
 * - 「全部失败 / 部分失败 / 重复」不能混成一句“成功”；
 * - 批量删除只移除真正成功的条目，失败的留在列表里。
 */

const api = vi.hoisted(() => ({
  listGalleryItems: vi.fn(),
  searchGalleryItems: vi.fn(),
  listGalleryAlbums: vi.fn(),
  listGalleryTags: vi.fn(),
  getGalleryStorage: vi.fn(),
  getGalleryLibrary: vi.fn(),
  getGalleryRetentionDays: vi.fn(),
  uploadGalleryImage: vi.fn(),
  batchGalleryItems: vi.fn(),
  trashGalleryItem: vi.fn(),
  updateGalleryItem: vi.fn(),
  listGalleryTrash: vi.fn(),
  restoreGalleryItem: vi.fn(),
  purgeGalleryTrash: vi.fn(),
  createGalleryAlbum: vi.fn(),
  deleteGalleryAlbum: vi.fn(),
  createGalleryTag: vi.fn(),
  deleteGalleryTag: vi.fn(),
  generateGalleryItemCaption: vi.fn(),
}))

vi.mock('../src/api/gallery', () => ({ GALLERY_LIBRARY: 'gallery', ...api }))
vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: vi.fn(async () => ({ value: null })),
    set: vi.fn(async () => {}),
  },
}))

import { ApiError } from '../src/api/client'
import {
  applyKeyword,
  deleteItem,
  describeError,
  enqueueFiles,
  gallery,
  generateCaptionForItem,
  generateMissingCaptions,
refreshAll,
  loadMore,
  retryImport,
  runBatch,
  setAlbumFilter,
  setUnfiledFilter,
} from '../src/stores/gallery'

async function settle(): Promise<void> {
  for (let index = 0; index < 12; index += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0))
  }
}

function imageFile(name = 'a.png', size = 2048): File {
  const file = new File(['x'], name, { type: 'image/png' })
  // jsdom 的 File.size 由内容决定；store 只读 name/type/size，这里覆盖成可控值
  Object.defineProperty(file, 'size', { value: size })
  return file
}

function videoFile(name = 'a.mp4'): File {
  return new File(['x'], name, { type: 'video/mp4' })
}

function resetGallery(): void {
  Object.assign(gallery, {
    open: false,
    items: [],
    cursor: null,
    loading: false,
    loadingMore: false,
    error: '',
    albums: [],
    tags: [],
    albumFilter: '',
    unfiledFilter: false,
    tagFilter: '',
    keyword: '',
    searchTotal: null,
    storage: null,
    aiAccess: null,
    indexState: '',
    selectionMode: false,
    selected: [],
    batchBusy: false,
    notice: '',
    failures: [],
    trashItems: [],
    trashCursor: null,
    trashLoading: false,
    retentionDays: 30,
    imports: [],
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  resetGallery()
  api.listGalleryItems.mockResolvedValue({ items: [], next_cursor: null, count: 0 })
  api.searchGalleryItems.mockResolvedValue({
    query: '海', items: [], next_cursor: null, count: 0, total: 0,
  })
  api.listGalleryAlbums.mockResolvedValue({ albums: [], count: 0 })
  api.listGalleryTags.mockResolvedValue({ tags: [], count: 0 })
  api.getGalleryStorage.mockResolvedValue({
    items: 0, bytes: 0, trash_items: 0, trash_bytes: 0, albums: [],
    unfiled: { items: 0, bytes: 0 },
  })
  api.getGalleryLibrary.mockResolvedValue({
    library_id: 'gallery', ai_access: false, index: { state: 'ready' },
  })
  api.getGalleryRetentionDays.mockResolvedValue(30)
  api.batchGalleryItems.mockResolvedValue({
    action: 'delete', requested: 1, succeeded: 1, failed: [],
  })
  api.listGalleryTrash.mockResolvedValue({
    items: [], next_cursor: null, count: 0, retention_days: 30, purged_expired: 0,
  })
})

describe('导入队列', () => {
  it('音视频不入队上传；图片成功时逐张给出结果', async () => {
    api.uploadGalleryImage.mockResolvedValue({ doc_id: 'd1', asset_id: 'a1' })
    enqueueFiles([videoFile(), imageFile()])
    await settle()

    expect(api.uploadGalleryImage).toHaveBeenCalledTimes(1)
    const video = gallery.imports.find((task) => task.name === 'a.mp4')
    expect(video?.state).toBe('failed')
    expect(video?.error).toBe('暂不支持音视频，请先转成文字或图片')
    const image = gallery.imports.find((task) => task.name === 'a.png')
    expect(image?.state).toBe('done')
    expect(gallery.notice).toBe('已存入 1 张，1 张失败（可逐张重试）')
    expect(gallery.failures[0]).toContain('a.mp4')
  })

  it('服务端 415 时显示同一句音视频文案，并明确“没有一张成功”', async () => {
    api.uploadGalleryImage.mockRejectedValue(
      new ApiError('http', 415, '请求失败（HTTP 415）', 'unsupported_media', '暂不支持音视频'),
    )
    enqueueFiles([imageFile()])
    await settle()

    expect(gallery.imports[0].state).toBe('failed')
    expect(gallery.imports[0].error).toBe('暂不支持音视频，请先转成文字或图片')
    expect(gallery.notice).toBe('这次没有图片入库成功，原因见下')
  })

  it('重复图片算“已在图库”，不算失败', async () => {
    api.uploadGalleryImage.mockRejectedValue(
      new ApiError('http', 409, '请求失败（HTTP 409）', 'item_exists', '这张图已在图库里'),
    )
    enqueueFiles([imageFile()])
    await settle()

    expect(gallery.imports[0].state).toBe('duplicate')
    expect(gallery.notice).toBe('已存入 1 张')
    expect(gallery.failures).toEqual([])
  })

  it('失败的图片可以单独重试，成功后会更新同一条', async () => {
    api.uploadGalleryImage
      .mockRejectedValueOnce(new ApiError('network', 0, '断网'))
      .mockResolvedValueOnce({ doc_id: 'd1', asset_id: 'a1' })
    enqueueFiles([imageFile()])
    await settle()

    expect(gallery.imports[0].state).toBe('failed')
    expect(api.uploadGalleryImage).toHaveBeenCalledTimes(1)

    retryImport(gallery.imports[0].id)
    await settle()

    expect(api.uploadGalleryImage).toHaveBeenCalledTimes(2)
    expect(gallery.imports[0].state).toBe('done')
    expect(gallery.imports[0].attempts).toBe(2)
  })
})

describe('批量与删除', () => {
  it('部分失败时保留失败条目，并把成功/失败数量说清楚', async () => {
    gallery.items = [
      { doc_id: 'd1', asset_id: 'a1', filename: 'one.png' },
      { doc_id: 'd2', asset_id: 'a2', filename: 'two.png' },
    ]
    gallery.selectionMode = true
    gallery.selected = ['d1', 'd2']
    api.batchGalleryItems.mockResolvedValue({
      action: 'delete',
      requested: 2,
      succeeded: 1,
      failed: [{ doc_id: 'd2', error: 'item_not_found' }],
    })

    const outcome = await runBatch({ action: 'delete', docIds: ['d1', 'd2'] })

    expect(outcome?.kind).toBe('partial')
    expect(gallery.items.map((item) => item.doc_id)).toEqual(['d2'])
    expect(gallery.selectionMode).toBe(false)
    expect(gallery.failures[0]).toContain('two.png')
  })

  it('单张删除进最近删除，并把条目从列表移除', async () => {
    gallery.items = [{ doc_id: 'd1', asset_id: 'a1' }]
    api.trashGalleryItem.mockResolvedValue({ action: 'delete', requested: 1, succeeded: 1, failed: [] })

    const result = await deleteItem('d1')

    expect(result.ok).toBe(true)
    expect(gallery.items).toEqual([])
    expect(gallery.notice).toContain('30 天内可以恢复')
  })

  it('自定义保留天数：进入图库刷新与首次删除前都读取服务端真实天数', async () => {
    api.getGalleryRetentionDays.mockResolvedValue(7)
    api.trashGalleryItem.mockResolvedValue({ action: 'delete', requested: 1, succeeded: 1, failed: [] })

    await refreshAll()
    expect(gallery.retentionDays).toBe(7)

    gallery.items = [{ doc_id: 'd1', asset_id: 'a1' }]
    const result = await deleteItem('d1')

    expect(result.ok).toBe(true)
    expect(gallery.notice).toContain('7 天内可以恢复')
  })
})

describe('错误提示口径（统一错误契约 {error: 码, detail: 中文}）', () => {
  it('优先展示 detail，不把稳定错误码当提示', () => {
    const error = new ApiError(
      'http', 400, '请求失败（HTTP 400）：图库标识非法', 'invalid_library', '图库标识非法')

    expect(describeError(error)).toBe('图库标识非法')
    expect(describeError(error)).not.toContain('invalid_library')
  })

  it('detail 缺失时退回 error 兜底', () => {
    const error = new ApiError('http', 400, '请求失败（HTTP 400）：invalid_library', 'invalid_library', '')

    expect(describeError(error)).toBe('请求失败（HTTP 400）：invalid_library')
  })
})

describe('未整理筛选与搜索分页', () => {
  it('「未整理」走服务端 unfiled，清掉 album_id 并回到第一页', async () => {
    api.listGalleryItems.mockResolvedValue({
      items: [{ doc_id: 'u1', asset_id: 'a1' }], next_cursor: 'old_next', count: 1,
    })
    await setAlbumFilter('alb_1')
    gallery.cursor = 'stale_cursor'

    await setUnfiledFilter(true)

    const call = api.listGalleryItems.mock.calls.at(-1)
    expect(call?.[1]).toMatchObject({ unfiled: true, album_id: undefined, cursor: null })
    expect(gallery.albumFilter).toBe('')
    expect(gallery.unfiledFilter).toBe(true)
    expect(gallery.items.map((item) => item.doc_id)).toEqual(['u1'])
    expect(gallery.cursor).toBe('old_next')
    expect(gallery.loading).toBe(false)
  })

  it('有关键词走 search 端点，加载更多带游标追加且不重复，并记录 total', async () => {
    api.searchGalleryItems
      .mockResolvedValueOnce({
        query: '海', items: [{ doc_id: 's1', asset_id: 'a1' }],
        next_cursor: 'page_2', count: 1, total: 2,
      })
      .mockResolvedValueOnce({
        query: '海', items: [{ doc_id: 's2', asset_id: 'a2' }],
        next_cursor: null, count: 1, total: 2,
      })

    await applyKeyword(' 海 ')
    expect(api.searchGalleryItems.mock.calls.at(-1)?.[0]).toBe('gallery')
    expect(api.searchGalleryItems.mock.calls.at(-1)?.[1]).toBe('海')
    expect(api.searchGalleryItems.mock.calls.at(-1)?.[2]).toMatchObject({
      cursor: null, unfiled: undefined, album_id: undefined,
    })
    expect(gallery.searchTotal).toBe(2)
    expect(gallery.cursor).toBe('page_2')
    expect(api.listGalleryItems).not.toHaveBeenCalled()

    await loadMore()

    expect(api.searchGalleryItems.mock.calls.at(-1)?.[2]).toMatchObject({ cursor: 'page_2' })
    expect(gallery.items.map((item) => item.doc_id)).toEqual(['s1', 's2'])
    expect(gallery.cursor).toBeNull()
  })

  it('搜索失败写入错误并结束加载状态，不保留旧列表', async () => {
    api.searchGalleryItems.mockRejectedValueOnce(new Error('服务端存储暂时不可用'))

    await applyKeyword('海')

    expect(gallery.error).toBe('服务端存储暂时不可用')
    expect(gallery.items).toEqual([])
    expect(gallery.loading).toBe(false)
    expect(gallery.cursor).toBeNull()
  })
})

describe('画面描述补生成', () => {
  it('批量补描述只处理待生成照片，遇到失败立即停止，已生成的保留', async () => {
    gallery.items = [
      { doc_id: 'p1', asset_id: 'a1', filename: '1.png', caption_pending: true, caption_preview: '' },
      { doc_id: 'p2', asset_id: 'a2', filename: '2.png', caption_pending: true, caption_preview: '' },
      { doc_id: 'p3', asset_id: 'a3', filename: '3.png', caption_pending: true, caption_preview: '' },
      { doc_id: 'ok', asset_id: 'a4', filename: '4.png', caption_pending: false, caption_preview: '已有' },
    ]
    api.generateGalleryItemCaption
      .mockResolvedValueOnce({ doc_id: 'p1', asset_id: 'a1', caption_pending: false, caption_preview: '日落' })
      .mockRejectedValueOnce(new ApiError(
        'http', 503, '图片理解能力未装配', 'vision_unavailable',
        '未装配看图模型（vision），请先在设置页配置看图模型后再生成描述'))

    const result = await generateMissingCaptions()

    expect(result.ok).toBe(false)
    expect(result.done).toBe(1)
    expect(result.total).toBe(3)
    expect(result.error).toContain('未装配看图模型')
    expect(api.generateGalleryItemCaption).toHaveBeenCalledTimes(2)
    expect(gallery.items.find((item) => item.doc_id === 'p1')?.caption_preview).toBe('日落')
    expect(gallery.items.find((item) => item.doc_id === 'p3')?.caption_pending).toBe(true)
  })

  it('单张补生成失败时不改动原条目，把错误原因交给界面', async () => {
    gallery.items = [
      { doc_id: 'p1', asset_id: 'a1', filename: '1.png', caption_pending: true, caption_preview: '' },
    ]
    api.generateGalleryItemCaption.mockRejectedValueOnce(new Error('转写超时'))

    const result = await generateCaptionForItem('p1')

    expect(result.ok).toBe(false)
    expect(result.error).toContain('转写超时')
    expect(gallery.items[0].caption_pending).toBe(true)
  })
})
