import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as knowledgeApi from '../src/api/knowledge'
import type { GalleryItem } from '../src/api/knowledge'
import { ApiError } from '../src/api/client'
import { clearAssetCache } from '../src/composables/useAuthenticatedAssets'
import GalleryView from '../src/views/GalleryView.vue'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return {
    ...actual,
    apiRequest: vi.fn(),
    authHeaders: vi.fn(() => undefined),
    currentApiBase: vi.fn(() => 'http://assistant.test'),
    joinUrl: vi.fn((base: string, path: string) => `${base}/${path}`),
    noteUnauthorized: vi.fn(),
  }
})

vi.mock('../src/api/knowledge', async () => {
  const actual = await vi.importActual<typeof import('../src/api/knowledge')>('../src/api/knowledge')
  return {
    ...actual,
    listLibraries: vi.fn(),
    listAlbums: vi.fn(),
    listTags: vi.fn(),
    galleryStorage: vi.fn(),
    listGalleryItems: vi.fn(),
    searchGallery: vi.fn(),
    listTrash: vi.fn(),
    restoreTrashItem: vi.fn(),
    purgeTrash: vi.fn(),
    deleteGalleryItem: vi.fn(),
    batchGalleryItems: vi.fn(),
    uploadGalleryImage: vi.fn(),
    updateGalleryItem: vi.fn(),
    generateGalleryItemCaption: vi.fn(),
    createAlbum: vi.fn(),
    renameAlbum: vi.fn(),
    deleteAlbum: vi.fn(),
    createTag: vi.fn(),
    renameTag: vi.fn(),
    deleteTag: vi.fn(),
  }
})

const api = vi.mocked(knowledgeApi)
const fetchMock = vi.fn()
let objectUrlSeq = 0

const ITEM: GalleryItem = {
  doc_id: 'kdoc_a',
  library_id: 'gallery',
  asset_id: 'ast_one',
  album_id: 'alb_one',
  album_name: '旅行',
  title: '海边',
  note: '傍晚的海边',
  width: 1024,
  height: 768,
  size: 2048,
  filename: 'sea.jpg',
  created_at: '2026-12-01T10:00:00Z',
  tags: [{ tag_id: 'tag_one', name: '风景' }, { tag_id: 'tag_two', name: '夏天' }],
  caption_preview: '一片黄昏下的海面',
}

const SECOND_ITEM: GalleryItem = {
  doc_id: 'kdoc_b',
  library_id: 'gallery',
  asset_id: 'ast_two',
  album_name: null,
  title: '',
  note: '',
  filename: 'cat.png',
  created_at: '2026-12-02T10:00:00Z',
  tags: [],
}

function mount(): { host: HTMLElement; vm: any } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const vm = createApp(GalleryView).mount(host)
  return { host, vm }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

function seed(overrides: Partial<{
  items: GalleryItem[]
  nextCursor: string | null
  aiAccess: boolean
  trashItems: GalleryItem[]
}> = {}): void {
  api.listLibraries.mockResolvedValue({
    default_library_id: 'default',
    count: 3,
    libraries: [
      {
        library_id: 'gallery',
        name: '图库',
        type: 'image',
        status: 'active',
        ai_access: overrides.aiAccess ?? false,
        index: {
          state: 'ready',
          documents: 2,
          failed_documents: 0,
          chunks: 2,
          vectors: 2,
          missing_vectors: 0,
        },
      },
    ],
  })
  api.listAlbums.mockResolvedValue({
    count: 1,
    albums: [{
      album_id: 'alb_one', name: '旅行', item_count: 1,
    }],
  })
  api.listTags.mockResolvedValue({
    count: 2,
    tags: [
      { tag_id: 'tag_one', name: '风景', item_count: 1 },
      { tag_id: 'tag_two', name: '夏天', item_count: 1 },
    ],
  })
  api.galleryStorage.mockResolvedValue({
    items: 2,
    bytes: 4096,
    trash_items: 1,
    trash_bytes: 1024,
    albums: [{ album_id: 'alb_one', name: '旅行', items: 1, bytes: 2048 }],
    unfiled: { items: 1, bytes: 2048 },
  })
  api.listGalleryItems.mockResolvedValue({
    items: overrides.items ?? [ITEM, SECOND_ITEM],
    next_cursor: overrides.nextCursor ?? null,
    count: (overrides.items ?? [ITEM, SECOND_ITEM]).length,
  })
  api.searchGallery.mockResolvedValue({
    query: '海面',
    items: overrides.items ?? [ITEM, SECOND_ITEM],
    next_cursor: overrides.nextCursor ?? null,
    count: (overrides.items ?? [ITEM, SECOND_ITEM]).length,
    total: (overrides.items ?? [ITEM, SECOND_ITEM]).length,
  })
  api.listTrash.mockResolvedValue({
    items: overrides.trashItems ?? [{
      ...ITEM,
      deleted_at: '2026-12-10T10:00:00Z',
      expires_at: '2099-01-09T10:00:00Z',
    }],
    next_cursor: null,
    count: 1,
    retention_days: 30,
    purged_expired: 0,
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  clearAssetCache()
  objectUrlSeq = 0
  fetchMock.mockReset()
  fetchMock.mockResolvedValue({
    ok: true,
    status: 200,
    blob: async () => new Blob(['image'], { type: 'image/jpeg' }),
  })
  vi.stubGlobal('fetch', fetchMock)
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    value: vi.fn(() => `blob:gallery-${++objectUrlSeq}`),
  })
  Object.defineProperty(URL, 'revokeObjectURL', {
    configurable: true,
    value: vi.fn(),
  })
  seed()
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('图库主界面', () => {
  it('网格渲染条目、相册、标签与存储占用', async () => {
    const { host } = mount()
    await flush()

    expect(api.listGalleryItems).toHaveBeenCalledWith('gallery', expect.objectContaining({
      album_id: undefined, unfiled: undefined, tag: undefined, cursor: null,
    }))
    expect(host.querySelector('[data-testid="gallery-grid"]')).not.toBeNull()
    expect(host.textContent).toContain('海边')
    expect(host.textContent).toContain('傍晚的海边')
    expect(host.textContent).toContain('旅行')
    expect(host.textContent).toContain('风景')
    expect(host.querySelector('[data-testid="gallery-storage"]')?.textContent).toContain('2 张')
    expect(host.querySelector('[data-testid="gallery-index"]')?.textContent).toContain('已就绪')
  })

  it('标签对象与纯字符串两种形状都渲染成名字，不出现 [object Object]', async () => {
    const stringTagged: GalleryItem = {
      ...SECOND_ITEM,
      doc_id: 'kdoc_c',
      asset_id: 'ast_three',
      title: '猫',
      tags: ['萌宠'],
    }
    api.listGalleryItems.mockResolvedValue({
      items: [ITEM, stringTagged],
      next_cursor: null,
      count: 2,
    })
    const { host } = mount()
    await flush()

    expect(host.querySelectorAll('.gallery-card-tags .gallery-chip')).toHaveLength(3)
    expect(host.textContent).toContain('风景')
    expect(host.textContent).toContain('夏天')
    expect(host.textContent).toContain('萌宠')
    expect(host.textContent).not.toContain('[object Object]')

    // 详情里的标签输入同样取名字（对象形状不能变成 [object Object]）
    ;(host.querySelector('.gallery-thumb') as HTMLElement).click()
    await flush()
    const tags = host.querySelector('[data-testid="gallery-detail-tags"]') as HTMLInputElement
    expect(tags.value).toBe('风景、夏天')
  })

  it('缩略图走 thumbnail 端点；最近删除条目改走回收目录预览端点', async () => {
    const { host } = mount()
    await flush()
    await flush()

    const thumbs = host.querySelectorAll('.gallery-thumb')
    expect(thumbs.length).toBe(2)
    const liveUrls = fetchMock.mock.calls.map((call) => String(call[0]))
    expect(liveUrls).toContain(
      'http://assistant.test/knowledge/libraries/gallery/items/kdoc_a/thumbnail')
    expect(liveUrls.some((url) => url.includes('/assets/ast_'))).toBe(false)
    expect(String(api.listGalleryItems.mock.calls[0]?.[0])).toBe('gallery')

    clearAssetCache()
    fetchMock.mockClear()
    ;(host.querySelector('[data-testid="gallery-trash-tab"]') as HTMLButtonElement).click()
    await flush()
    await flush()

    const trashUrls = fetchMock.mock.calls.map((call) => String(call[0]))
    expect(trashUrls).toContain(
      'http://assistant.test/knowledge/libraries/gallery/trash/kdoc_a/thumbnail')
    expect(trashUrls.some((url) => url.includes('/assets/ast_'))).toBe(false)
  })

  it('缩略图走 thumbnail 端点（网格/列表），详情大图取 /assets/<asset_id>', async () => {
    const { host } = mount()
    await flush()
    await flush()

    const gridThumbs = host.querySelectorAll('.gallery-thumb')
    expect(gridThumbs.length).toBe(2)
    expect(host.querySelectorAll('.gallery-thumb img')).toHaveLength(2)
    const gridUrls = fetchMock.mock.calls.map((call) => String(call[0]))
    expect(gridUrls).toContain(
      'http://assistant.test/knowledge/libraries/gallery/items/kdoc_a/thumbnail')
    expect(gridUrls).toContain(
      'http://assistant.test/knowledge/libraries/gallery/items/kdoc_b/thumbnail')
    expect(gridUrls.some((url) => url.includes('/assets/ast_one'))).toBe(false)

    // 切到列表视图：清掉缓存后列表同样按条目 doc_id 请求 thumbnail 端点
    clearAssetCache()
    fetchMock.mockClear()
    ;(host.querySelector('.gallery-layout-switch button[title="列表视图"]') as HTMLButtonElement).click()
    await flush()
    await flush()
    expect(host.querySelectorAll('.gallery-table .gallery-thumb-small img')).toHaveLength(2)
    const listUrls = fetchMock.mock.calls.map((call) => String(call[0]))
    expect(listUrls).toContain(
      'http://assistant.test/knowledge/libraries/gallery/items/kdoc_a/thumbnail')
    expect(listUrls).toContain(
      'http://assistant.test/knowledge/libraries/gallery/items/kdoc_b/thumbnail')

    // 详情大图仍取原件 /assets/<asset_id>
    clearAssetCache()
    fetchMock.mockClear()
    ;(host.querySelector('.gallery-thumb-small') as HTMLElement).click()
    await flush()
    await flush()
    expect(host.querySelector('.gallery-detail-preview img')).not.toBeNull()
    const detailUrls = fetchMock.mock.calls.map((call) => String(call[0]))
    expect(detailUrls).toContain('http://assistant.test/assets/ast_one')
    expect(detailUrls.some((url) => url.includes('/thumbnail'))).toBe(false)
  })

  it('缩略图加载失败时显示占位，不影响其他图片', async () => {
    fetchMock.mockResolvedValue({ ok: false, status: 404, blob: async () => new Blob([]) })
    const { host } = mount()
    await flush()
    await flush()

    const img = host.querySelector('.gallery-thumb img') as HTMLImageElement
    expect(img).not.toBeNull()
    img.dispatchEvent(new Event('error'))
    await flush()

    const placeholder = host.querySelector('.gallery-thumb .authed-image-failed')
    expect(placeholder).not.toBeNull()
    expect(placeholder?.getAttribute('title')).toContain('无法显示')
    expect(host.querySelectorAll('.gallery-thumb').length).toBe(2)
  })

  it('「未整理」把 unfiled 交给服务端（不带 album_id），并回到第一页', async () => {
    seed({ nextCursor: 'cursor_next' })
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="gallery-unfiled-filter"]') as HTMLButtonElement).click()
    await flush()

    const lastCall = api.listGalleryItems.mock.calls.at(-1)
    expect(lastCall?.[1]).toMatchObject({
      album_id: undefined,
      unfiled: true,
      cursor: null,
    })
    expect(host.querySelector('[data-testid="gallery-unfiled-filter"]')?.className)
      .toContain('active')
    expect(host.querySelector('.gallery-filter-hint')?.textContent).toContain('未整理')
  })

  it('未整理没有照片时显示筛选空态而不是空图库文案', async () => {
    const { host } = mount()
    await flush()
    api.listGalleryItems.mockResolvedValue({ items: [], next_cursor: null, count: 0 })

    ;(host.querySelector('[data-testid="gallery-unfiled-filter"]') as HTMLButtonElement).click()
    await flush()

    expect(host.querySelector('[data-testid="gallery-empty"]')?.textContent)
      .toContain('没有符合条件的照片')
  })

  it('AI 访问默认关闭时明确提示模型检索不到图库', async () => {
    const { host } = mount()
    await flush()

    expect(host.querySelector('[data-testid="gallery-ai-chip"]')?.textContent).toContain('AI 未开启')
    expect(host.textContent).toContain('AI 访问已关闭')
  })

  it('空图库给出可操作的空状态文案', async () => {
    seed({ items: [] })
    const { host } = mount()
    await flush()

    expect(host.querySelector('[data-testid="gallery-empty"]')?.textContent)
      .toContain('图库还是空的')
  })

  it('按相册筛选时把 album_id 传给服务端', async () => {
    const { host } = mount()
    await flush()

    const rows = Array.from(host.querySelectorAll('.gallery-side-row')) as HTMLElement[]
    const albumRow = rows.find((row) => row.textContent?.includes('旅行'))
    albumRow?.click()
    await flush()

    const lastCall = api.listGalleryItems.mock.calls.at(-1)
    expect(lastCall?.[1]).toMatchObject({ album_id: 'alb_one' })
  })

  it('搜索走 search 端点（相关度排序），并展示命中总数', async () => {
    const { host } = mount()
    await flush()

    const search = host.querySelector('[data-testid="gallery-search"]') as HTMLInputElement
    search.value = '海面'
    search.dispatchEvent(new Event('input'))
    const submit = Array.from(host.querySelectorAll('.gallery-toolbar .btn-sm'))
      .find((node) => node.textContent?.includes('搜索')) as HTMLButtonElement
    submit.click()
    await flush()

    const call = api.searchGallery.mock.calls.at(-1)
    expect(call?.[0]).toBe('gallery')
    expect(call?.[1]).toBe('海面')
    expect(call?.[2]).toMatchObject({ cursor: null, limit: 60 })
    expect(api.listGalleryItems).toHaveBeenCalledTimes(1) // 只有首屏列表，搜索不重复拉列表
    expect(host.querySelector('[data-testid="gallery-search-total"]')?.textContent)
      .toContain('找到 2 张')
  })

  it('搜索结果分页：加载更多带上一页游标追加，不重复不丢项', async () => {
    api.searchGallery
      .mockResolvedValueOnce({
        query: '海', items: [ITEM], next_cursor: 'cur_page_2', count: 1, total: 2,
      })
      .mockResolvedValueOnce({
        query: '海', items: [SECOND_ITEM], next_cursor: null, count: 1, total: 2,
      })
    const { host } = mount()
    await flush()

    const search = host.querySelector('[data-testid="gallery-search"]') as HTMLInputElement
    search.value = '海'
    search.dispatchEvent(new Event('input'))
    ;(Array.from(host.querySelectorAll('.gallery-toolbar .btn-sm'))
      .find((node) => node.textContent?.includes('搜索')) as HTMLButtonElement).click()
    await flush()

    const more = host.querySelector('.gallery-more .btn-sm') as HTMLButtonElement
    expect(more?.textContent).toContain('加载更多')
    more.click()
    await flush()

    expect(api.searchGallery.mock.calls.at(-1)?.[2]).toMatchObject({ cursor: 'cur_page_2' })
    expect(host.querySelectorAll('.gallery-card')).toHaveLength(2)
    expect(host.querySelector('.gallery-more')).toBeNull()
  })

  it('搜索失败显示错误提示并结束加载状态', async () => {
    api.searchGallery.mockRejectedValueOnce(new Error('检索服务暂时不可用'))
    const { host } = mount()
    await flush()

    const search = host.querySelector('[data-testid="gallery-search"]') as HTMLInputElement
    search.value = '海'
    search.dispatchEvent(new Event('input'))
    ;(Array.from(host.querySelectorAll('.gallery-toolbar .btn-sm'))
      .find((node) => node.textContent?.includes('搜索')) as HTMLButtonElement).click()
    await flush()

    expect(host.textContent).toContain('检索服务暂时不可用')
    expect(host.querySelector('[data-testid="gallery-loading"]')).toBeNull()
  })

  it('批量删除逐条报告失败并显示部分失败原因', async () => {
    api.batchGalleryItems.mockResolvedValue({
      action: 'delete',
      requested: 2,
      succeeded: 1,
      failed: [{ doc_id: 'kdoc_b', error: 'item_not_found' }],
    })
    const { host } = mount()
    await flush()

    const boxes = host.querySelectorAll('.gallery-card input[type="checkbox"]') as NodeListOf<HTMLInputElement>
    boxes[0].checked = true
    boxes[0].dispatchEvent(new Event('change'))
    boxes[1].checked = true
    boxes[1].dispatchEvent(new Event('change'))
    await flush()

    expect(host.querySelector('[data-testid="gallery-batch-bar"]')).not.toBeNull()
    ;(host.querySelector('[data-testid="gallery-batch-delete"]') as HTMLButtonElement).click()
    await flush()

    expect(api.batchGalleryItems).toHaveBeenCalledWith('gallery', {
      action: 'delete',
      doc_ids: ['kdoc_a', 'kdoc_b'],
    })
    expect(host.querySelector('[data-testid="gallery-partial-failures"]')?.textContent)
      .toContain('item_not_found')
    expect(host.querySelector('[data-testid="gallery-notice"]')?.textContent)
      .toContain('成功 1 个')
  })

  it('上传部分失败时保留成功计数并逐条列出原因', async () => {
    api.uploadGalleryImage
      .mockResolvedValueOnce({ item: ITEM })
      .mockRejectedValueOnce(new Error('暂不支持音视频，请先转成文字或图片'))
    const { host } = mount()
    await flush()

    const input = host.querySelector('[data-testid="gallery-upload-input"]') as HTMLInputElement
    const photo = new File(['x'], 'sea.jpg', { type: 'image/jpeg' })
    const clip = new File(['y'], 'clip.mp4', { type: 'video/mp4' })
    Object.defineProperty(input, 'files', { value: [photo, clip], configurable: true })
    input.dispatchEvent(new Event('change'))
    await flush()
    await flush()

    expect(host.querySelector('[data-testid="gallery-partial-failures"]')?.textContent)
      .toContain('暂不支持音视频')
    expect(host.querySelector('[data-testid="gallery-notice"]')?.textContent)
      .toContain('已存入 1 张')
  })

  it('上传重复图不算失败，部分重复与全部重复的提示口径与安卓一致', async () => {
    const dupError = () => new ApiError(
      'http', 409, '这张图已在图库里（同库相同文件只收一次）', undefined, { error: 'item_exists' })

    // 1) 一张存入、两张已在图库 → 不弹错误横幅、不进失败列表
    api.uploadGalleryImage
      .mockResolvedValueOnce({ ...ITEM })
      .mockRejectedValueOnce(dupError())
      .mockRejectedValueOnce(dupError())
    const { host } = mount()
    await flush()

    const input = host.querySelector('[data-testid="gallery-upload-input"]') as HTMLInputElement
    const files = [
      new File(['1'], 'new.jpg', { type: 'image/jpeg' }),
      new File(['2'], 'dup1.jpg', { type: 'image/jpeg' }),
      new File(['3'], 'dup2.jpg', { type: 'image/jpeg' }),
    ]
    Object.defineProperty(input, 'files', { value: files, configurable: true })
    input.dispatchEvent(new Event('change'))
    await flush()
    await flush()

    expect(host.querySelector('[data-testid="gallery-partial-failures"]')).toBeNull()
    expect(host.querySelector('[data-testid="error-banner"]')).toBeNull()
    expect(host.querySelector('[data-testid="gallery-notice"]')?.textContent)
      .toBe('已存入 1 张，2 张已在图库')

    // 2) 全部重复 → 只显示「均已在图库」，不当作「没有入库成功」报错
    api.uploadGalleryImage.mockReset()
      .mockRejectedValueOnce(dupError())
      .mockRejectedValueOnce(dupError())
    Object.defineProperty(input, 'files', {
      value: files.slice(1), configurable: true,
    })
    input.dispatchEvent(new Event('change'))
    await flush()
    await flush()

    expect(host.querySelector('[data-testid="error-banner"]')).toBeNull()
    expect(host.querySelector('[data-testid="gallery-partial-failures"]')).toBeNull()
    expect(host.querySelector('[data-testid="gallery-notice"]')?.textContent)
      .toBe('2 张均已在图库')
  })

  it('删除照片走「最近删除」而不是永久删除', async () => {
    api.deleteGalleryItem.mockResolvedValue({
      deleted: true, trash: true, retention_days: 30, expires_at: '2099-01-01T00:00:00Z',
    })
    const { host } = mount()
    await flush()

    const cardDelete = Array.from(host.querySelectorAll('.gallery-card-actions .danger'))[0] as HTMLButtonElement
    cardDelete.click()
    await flush()

    expect(api.deleteGalleryItem).toHaveBeenCalledWith('gallery', 'kdoc_a')
    expect(host.querySelector('[data-testid="gallery-notice"]')?.textContent)
      .toContain('最近删除')
  })

  it('最近删除页展示保留天数与剩余天数，并支持恢复', async () => {
    api.restoreTrashItem.mockResolvedValue({ restored: true, item: ITEM })
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="gallery-trash-tab"]') as HTMLButtonElement).click()
    await flush()

    expect(api.listTrash).toHaveBeenCalled()
    expect(host.textContent).toContain('保留 30 天')
    expect(host.textContent).toContain('还剩')
    ;(host.querySelector('[data-testid="gallery-trash-restore"]') as HTMLButtonElement).click()
    await flush()

    expect(api.restoreTrashItem).toHaveBeenCalledWith('gallery', 'kdoc_a')
  })

  it('清空最近删除需要二次确认，并提示永久删除与释放空间', async () => {
    api.purgeTrash.mockResolvedValue({
      purged: 1, documents_removed: 1, libraries_removed: 0,
      assets_purged: 1, files_removed: 1, bytes_freed: 2048,
    })
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="gallery-trash-tab"]') as HTMLButtonElement).click()
    await flush()

    const purge = host.querySelector('[data-testid="gallery-trash-purge"]') as HTMLButtonElement
    purge.click()
    await flush()
    expect(api.purgeTrash).not.toHaveBeenCalled()
    expect(purge.textContent).toContain('确认清空')

    purge.click()
    await flush()
    expect(api.purgeTrash).toHaveBeenCalledWith('gallery')
    const notice = host.querySelector('[data-testid="gallery-notice"]')?.textContent || ''
    expect(notice).toContain('永久删除')
    expect(notice).toContain('释放')
    expect(host.textContent).toContain('永久删除')
  })

  it('详情抽屉保存备注、相册与标签', async () => {
    api.updateGalleryItem.mockResolvedValue({ ...ITEM, note: '新备注' })
    const { host } = mount()
    await flush()

    ;(host.querySelector('.gallery-thumb') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="gallery-detail"]')).not.toBeNull()

    const note = host.querySelector('[data-testid="gallery-detail-note"]') as HTMLTextAreaElement
    note.value = '新备注'
    note.dispatchEvent(new Event('input'))
    const tags = host.querySelector('[data-testid="gallery-detail-tags"]') as HTMLInputElement
    tags.value = '风景，夜景'
    tags.dispatchEvent(new Event('input'))
    ;(host.querySelector('[data-testid="gallery-detail-save"]') as HTMLButtonElement).click()
    await flush()

    expect(api.updateGalleryItem).toHaveBeenCalledWith('gallery', 'kdoc_a', {
      title: '海边',
      note: '新备注',
      album_id: 'alb_one',
      tags: ['风景', '夜景'],
    })
  })

  it('删相册提示照片回到未整理（不删照片）', async () => {
    api.deleteAlbum.mockResolvedValue({ deleted: true, items_unfiled: 3 })
    const { host } = mount()
    await flush()

    const albumRow = Array.from(host.querySelectorAll('.gallery-side-row'))
      .find((row) => row.textContent?.includes('旅行')) as HTMLElement
    const tools = albumRow.querySelectorAll('.gallery-side-tools .gallery-mini')
    ;(tools[tools.length - 1] as HTMLButtonElement).click()
    await flush()

    const confirm = host.querySelector('.gallery-confirm .btn-sm') as HTMLButtonElement
    expect(host.querySelector('.gallery-confirm')?.textContent).toContain('不会被删')
    confirm.click()
    await flush()

    expect(api.deleteAlbum).toHaveBeenCalledWith('gallery', 'alb_one')
    expect(host.querySelector('[data-testid="gallery-notice"]')?.textContent)
      .toContain('回到「未整理」')
  })

  it('无画面描述的照片详情显示待生成提示，点按钮补生成后展示新描述', async () => {
    seed({
      items: [
        { ...ITEM, caption_preview: '', caption_pending: true },
        SECOND_ITEM,
      ],
    })
    api.generateGalleryItemCaption.mockResolvedValue({
      ...ITEM, caption_preview: '补写：清晨的海', caption_pending: false,
    })
    const { host } = mount()
    await flush()

    ;(host.querySelector('.gallery-thumb') as HTMLElement).click()
    await flush()
    expect(host.textContent).toContain('暂未生成画面描述')

    ;(host.querySelector('[data-testid="gallery-detail-gen-caption"]') as HTMLButtonElement).click()
    await flush()

    expect(api.generateGalleryItemCaption).toHaveBeenCalledWith('gallery', 'kdoc_a')
    expect(host.querySelector('.gallery-detail-caption')?.textContent).toContain('补写：清晨的海')
  })

  it('批量补生成画面描述在首张失败时停止并如实提示原因', async () => {
    seed({
      items: [
        { ...ITEM, caption_preview: '', caption_pending: true },
        { ...SECOND_ITEM, caption_preview: '', caption_pending: true },
      ],
    })
    api.generateGalleryItemCaption.mockRejectedValue(new Error('未装配看图模型，请先配置'))
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="gallery-gen-missing-captions"]') as HTMLButtonElement).click()
    await flush()

    expect(api.generateGalleryItemCaption).toHaveBeenCalledTimes(1)
    expect(host.textContent).toContain('已生成 0/2 张')
    expect(host.textContent).toContain('未装配看图模型')
  })
})
