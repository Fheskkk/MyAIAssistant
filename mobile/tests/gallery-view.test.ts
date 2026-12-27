// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 图库页面的骨架行为：空态、网格渲染、多选批量条、最近删除与清空确认。
 * 只断言 DOM 上看得见的东西；业务口径由 gallery-store / gallery-format 的单测守护。
 */

const api = vi.hoisted(() => ({
  listGalleryItems: vi.fn(),
  searchGalleryItems: vi.fn(),
  listGalleryAlbums: vi.fn(),
  listGalleryTags: vi.fn(),
  getGalleryStorage: vi.fn(),
  getGalleryLibrary: vi.fn(),
  getGalleryRetentionDays: vi.fn(),
  listGalleryTrash: vi.fn(),
  restoreGalleryItem: vi.fn(),
  purgeGalleryTrash: vi.fn(),
  uploadGalleryImage: vi.fn(),
  batchGalleryItems: vi.fn(),
  trashGalleryItem: vi.fn(),
  updateGalleryItem: vi.fn(),
  createGalleryAlbum: vi.fn(),
  deleteGalleryAlbum: vi.fn(),
  createGalleryTag: vi.fn(),
  deleteGalleryTag: vi.fn(),
}))

const sharePicker = vi.hoisted(() => ({
  pickImagesFromSystemPicker: vi.fn(async () =>
    null as { files: File[]; truncatedCount: number } | null),
}))

const assets = vi.hoisted(() => ({
  loadAssetUrl: vi.fn(async () => null),
loadTrashThumbnailUrl: vi.fn(async () => null),
  loadGalleryThumbUrl: vi.fn(async () => 'blob:thumb'),
  playAsset: vi.fn(async () => true),
  playingAssetId: { value: '' },
}))

vi.mock('../src/api/gallery', () => ({ GALLERY_LIBRARY: 'gallery', ...api }))
vi.mock('../src/gallery/share', () => sharePicker)
vi.mock('../src/api/assets', () => assets)
vi.mock('@capacitor/app', () => ({
  App: { addListener: vi.fn(async () => ({ remove: vi.fn(async () => {}) })) },
}))
vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: vi.fn(async () => ({ value: null })),
    set: vi.fn(async () => {}),
  },
}))

import GalleryView from '../src/views/GalleryView.vue'
import { gallery } from '../src/stores/gallery'
import { loadAssetUrl, loadTrashThumbnailUrl } from '../src/api/assets'

const mockedLoadAssetUrl = vi.mocked(loadAssetUrl)
const mockedLoadTrashThumb = vi.mocked(loadTrashThumbnailUrl)

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
  await new Promise((resolve) => setTimeout(resolve, 0))
  await nextTick()
}

/** fake timers 下的微任务刷新（不依赖真实 setTimeout）。 */
async function flushMicro(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(GalleryView).mount(host)
  return host
}

function chip(host: HTMLElement, text: string): HTMLElement {
  const found = Array.from(host.querySelectorAll<HTMLElement>('.strip-chip'))
    .find((node) => (node.textContent || '').includes(text))
  if (!found) throw new Error(`找不到 chip：${text}`)
  return found
}

function resetGallery(): void {
  Object.assign(gallery, {
    items: [],
    albums: [],
    tags: [],
    cursor: null,
    loading: false,
    error: '',
    notice: '',
    failures: [],
    selected: [],
    selectionMode: false,
    trashItems: [],
    trashCursor: null,
    trashLoading: false,
    retentionDays: 30,
    imports: [],
    viewMode: 'grid',
    albumFilter: '',
    unfiledFilter: false,
    tagFilter: '',
    keyword: '',
    searchTotal: null,
    storage: null,
    aiAccess: null,
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
  resetGallery()
  assets.loadGalleryThumbUrl.mockResolvedValue('blob:thumb')
  assets.loadAssetUrl.mockResolvedValue(null)
  api.listGalleryItems.mockResolvedValue({
    items: [
      {
        doc_id: 'd1', asset_id: 'a1', filename: 'one.png', album_name: '旅行',
        note: '日落下的海面', tags: [{ name: '海' }],
      },
      { doc_id: 'd2', asset_id: 'a2', filename: 'two.png' },
    ],
    next_cursor: null,
    count: 2,
  })
  api.searchGalleryItems.mockResolvedValue({
    query: '海',
    items: [{ doc_id: 'd1', asset_id: 'a1', filename: 'one.png' }],
    next_cursor: null,
    count: 1,
    total: 1,
  })
  api.listGalleryAlbums.mockResolvedValue({ albums: [{ album_id: 'alb1', name: '旅行', item_count: 1 }], count: 1 })
  api.listGalleryTags.mockResolvedValue({ tags: [{ tag_id: 't1', name: '海', item_count: 1 }], count: 1 })
  api.getGalleryStorage.mockResolvedValue({
    items: 2, bytes: 2048, trash_items: 1, trash_bytes: 1024,
    albums: [], unfiled: { items: 1, bytes: 1024 },
  })
  api.getGalleryLibrary.mockResolvedValue({ library_id: 'gallery', ai_access: false, index: { state: 'ready' } })
  api.getGalleryRetentionDays.mockResolvedValue(30)
  api.listGalleryTrash.mockResolvedValue({
    items: [{ doc_id: 'd9', asset_id: 'a9', filename: 'gone.png', expires_at: null }],
    next_cursor: null,
    count: 1,
    retention_days: 30,
    purged_expired: 0,
  })
  api.purgeGalleryTrash.mockResolvedValue({
    purged: 1, documents_removed: 1, libraries_removed: 0,
    assets_purged: 1, files_removed: 1, bytes_freed: 2048,
  })
})

describe('GalleryView', () => {
  it('空图库给出可执行的下一步，而不是只显示 0', async () => {
    api.listGalleryItems.mockResolvedValue({ items: [], next_cursor: null, count: 0 })
    const host = mount()
    await flush()

    expect(host.querySelector('.gallery-empty')?.textContent).toContain('图库还是空的')
    expect(host.textContent).toContain('存入图库')
  })

  it('渲染网格条目，缩略图走服务端 thumbnail 端点，点开后进入详情', async () => {
    const host = mount()
    await flush()

    const cards = host.querySelectorAll('.gallery-card')
    expect(cards.length).toBe(2)
    expect(assets.loadGalleryThumbUrl).toHaveBeenCalledWith('d1')
    expect(assets.loadGalleryThumbUrl).toHaveBeenCalledWith('d2')
    ;(cards[0] as HTMLElement).click()
    await flush()

    expect(host.querySelector('.detail-sheet')).toBeTruthy()
    const detailText = host.querySelector('.detail-sheet')?.textContent || ''
    expect(detailText).toContain('备注（用于搜索）')
    expect(detailText).not.toContain('画面描述')
  })

  it('「未整理」是服务端筛选入口：传 unfiled=true、回到第一页，空态提示筛选无结果', async () => {
    const host = mount()
    await flush()

    chip(host, '相册：').click()
    await flush()
    ;(host.querySelector('[data-testid="gallery-unfiled-filter"]') as HTMLElement).click()
    await flush()

    const call = api.listGalleryItems.mock.calls.at(-1)
    expect(call?.[1]).toMatchObject({ unfiled: true, album_id: undefined, cursor: null })
    expect(chip(host, '相册：').textContent).toContain('未整理')

    api.listGalleryItems.mockResolvedValue({ items: [], next_cursor: null, count: 0 })
    chip(host, '相册：').click()
    await flush()
    ;(host.querySelector('[data-testid="gallery-unfiled-filter"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('.gallery-empty')?.textContent).toContain('没有符合条件的照片')
  })

  it('搜索走 search 端点并支持加载更多，结果不重复，命中总数在网格上方', async () => {
    api.searchGalleryItems
      .mockResolvedValueOnce({
        query: '海', items: [{ doc_id: 's1', asset_id: 'a1' }],
        next_cursor: 'p2', count: 1, total: 2,
      })
      .mockResolvedValueOnce({
        query: '海', items: [{ doc_id: 's2', asset_id: 'a2' }],
        next_cursor: null, count: 1, total: 2,
      })
    const host = mount()
    await flush()

    vi.useFakeTimers()
    try {
      const input = host.querySelector('[data-testid="gallery-search"]') as HTMLInputElement
      input.value = '海'
      input.dispatchEvent(new Event('input'))
      await nextTick()
      await vi.advanceTimersByTimeAsync(400)
      await flushMicro()

      expect(api.searchGalleryItems.mock.calls.at(-1)?.[0]).toBe('gallery')
      expect(api.searchGalleryItems.mock.calls.at(-1)?.[1]).toBe('海')
      const total = host.querySelector('[data-testid="gallery-search-total"]')
      expect(total?.textContent).toContain('找到 2 张')
      const grid = host.querySelector('.gallery-grid')
      expect(grid).not.toBeNull()
      // 命中总数在网格上方（文档顺序里 total 先于 grid）
      expect(total!.compareDocumentPosition(grid!) & Node.DOCUMENT_POSITION_FOLLOWING)
        .toBeTruthy()
      expect(host.querySelectorAll('.gallery-card')).toHaveLength(1)

      const more = host.querySelector('.load-more') as HTMLButtonElement
      expect(more).toBeTruthy()
      more.click()
      await flushMicro()

      expect(api.searchGalleryItems.mock.calls.at(-1)?.[2]).toMatchObject({ cursor: 'p2' })
      expect(host.querySelectorAll('.gallery-card')).toHaveLength(2)
      expect(host.querySelector('.load-more')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('缩略图加载失败时显示「预览失败」占位', async () => {
    assets.loadGalleryThumbUrl.mockResolvedValue(null)
    const host = mount()
    await flush()
    await flush()

    const placeholders = host.querySelectorAll('.gallery-thumb .thumb-placeholder')
    expect(placeholders).toHaveLength(2)
    expect(placeholders[0]?.textContent).toContain('预览失败')
  })

  it('进入选择模式后批量条出现，点条目计数', async () => {
    const host = mount()
    await flush()

    ;(host.querySelector('[data-testid="gallery-select"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('.gallery-batchbar')).toBeTruthy()

    ;(host.querySelectorAll('.gallery-card')[1] as HTMLElement).click()
    await flush()
    expect(host.querySelector('.batch-count')?.textContent).toBe('已选 1 张')
  })

  it('最近删除可切换、可恢复入口存在，清空必须二次确认', async () => {
    const host = mount()
    await flush()

    chip(host, '最近删除').click()
    await flush()

    expect(api.listGalleryTrash).toHaveBeenCalled()
    expect(host.querySelector('.trash-hint')?.textContent).toContain('30 天')

    ;(host.querySelector('[data-testid="gallery-purge-trash"]') as HTMLElement).click()
    await flush()

    expect(host.querySelector('.gallery-dialog')?.textContent).toContain('清空最近删除？')
    expect(api.purgeGalleryTrash).not.toHaveBeenCalled()

    const confirm = Array.from(host.querySelectorAll<HTMLElement>('.gallery-dialog .warm-btn'))
      .find((node) => (node.textContent || '').includes('清空'))
    confirm?.click()
    await flush()

    expect(api.purgeGalleryTrash).toHaveBeenCalledTimes(1)
    expect(gallery.notice).toContain('永久删除')
    expect(gallery.notice).toContain('释放')
  })

  it('最近删除条目预览走回收目录缩略图端点，不请求已移走的 /assets 原件', async () => {
    const host = mount()
    await flush()
    mockedLoadTrashThumb.mockClear()
    mockedLoadAssetUrl.mockClear()

    chip(host, '最近删除').click()
    await flush()

    expect(mockedLoadTrashThumb).toHaveBeenCalledWith('gallery', 'd9')
    expect(mockedLoadAssetUrl).not.toHaveBeenCalledWith('a9')
  })

  it('进入图库读取服务端保留天数：自定义 7 天时删除确认文案使用真实天数', async () => {
    api.getGalleryRetentionDays.mockResolvedValue(7)
    api.trashGalleryItem.mockResolvedValue({
      action: 'delete', requested: 1, succeeded: 1, failed: [],
    })
    const host = mount()
    await flush()

    expect(gallery.retentionDays).toBe(7)
    ;(host.querySelector('.gallery-card') as HTMLElement).click()
    await flush()
    const deleteButton = Array.from(host.querySelectorAll<HTMLElement>('button'))
      .find((node) => (node.textContent || '').includes('删除（移入最近删除）'))
    expect(deleteButton).toBeTruthy()
    deleteButton?.click()
    await flush()

    expect(host.querySelector('.gallery-dialog')?.textContent).toContain('保留 7 天')
  })
})

describe('备注编辑与相册选图来源', () => {
  it('详情只展示可编辑备注，超过 2000 字的长备注可完整输入并保存', async () => {
    const longNote = '朵朵第一次看雪'.repeat(350) // 2100 字，超过旧 2000 上限
    api.listGalleryItems.mockResolvedValue({
      items: [{
        doc_id: 'd9', asset_id: 'a9', filename: 'p.png',
        note: longNote, tags: [],
      }],
      next_cursor: null,
      count: 1,
    })
    api.updateGalleryItem.mockResolvedValue({
      doc_id: 'd9', asset_id: 'a9', filename: 'p.png',
      note: longNote + '结尾', tags: [],
    })
    const host = mount()
    await flush()

    ;(host.querySelector('.gallery-card') as HTMLElement).click()
    await flush()
    expect(host.textContent).not.toContain('画面描述')
    expect(host.querySelector('[data-testid="gallery-detail-gen-caption"]')).toBeNull()

    const textarea = host.querySelector('.detail-sheet textarea') as HTMLTextAreaElement
    expect(textarea.maxLength).toBe(50000)
    expect(textarea.value).toBe(longNote)

    textarea.value = longNote + '结尾'
    textarea.dispatchEvent(new Event('input'))
    const saveBtn = Array.from(host.querySelectorAll<HTMLButtonElement>('.detail-actions button'))
      .find((btn) => btn.textContent?.trim() === '保存') as HTMLButtonElement
    saveBtn.click()
    await flush()

    expect(api.updateGalleryItem).toHaveBeenCalledWith(
      'd9', expect.objectContaining({ note: longNote + '结尾' }))
  })

  describe('从相册选择入口', () => {
    beforeEach(() => {
      sharePicker.pickImagesFromSystemPicker.mockReset().mockResolvedValue(null)
    })

    async function openImport(host: HTMLElement): Promise<HTMLButtonElement> {
      ;(host.querySelector('[data-testid="gallery-import"]') as HTMLButtonElement).click()
      await flush()
      const button = Array.from(host.querySelectorAll<HTMLButtonElement>('.import-actions button'))
        .find((node) => (node.textContent || '').includes('从相册选择'))
      if (!button) throw new Error('导入面板里找不到「从相册选择」按钮')
      return button
    }

    it('系统照片选择器选中图片后直接入导入队列，不再触发文件选择框', async () => {
      sharePicker.pickImagesFromSystemPicker.mockResolvedValueOnce({
        files: [new File(['a'], 'from-picker.jpg', { type: 'image/jpeg' })],
        truncatedCount: 0,
      })
      api.uploadGalleryImage.mockResolvedValue({ doc_id: 'new1', asset_id: 'na1' })
      const host = mount()
      await flush()
      const button = await openImport(host)
      const albumInput = host.querySelector('[data-testid="gallery-album-input"]') as HTMLInputElement
      const inputClick = vi.spyOn(albumInput, 'click').mockImplementation(() => {})

      button.click()
      await flush()

      expect(sharePicker.pickImagesFromSystemPicker).toHaveBeenCalledTimes(1)
      expect(inputClick).not.toHaveBeenCalled()
      expect(gallery.imports.map((task) => task.name)).toContain('from-picker.jpg')
    })

    it('用户在系统选择器里取消时不再弹出文件选择框', async () => {
      sharePicker.pickImagesFromSystemPicker.mockResolvedValueOnce({
        files: [], truncatedCount: 0,
      })
      const host = mount()
      await flush()
      const button = await openImport(host)
      const albumInput = host.querySelector('[data-testid="gallery-album-input"]') as HTMLInputElement
      const inputClick = vi.spyOn(albumInput, 'click').mockImplementation(() => {})

      button.click()
      await flush()

      expect(inputClick).not.toHaveBeenCalled()
      expect(gallery.imports).toHaveLength(0)
    })

    it('多选超过 100 张被截断时明确提示多出的张数，再次取消后提示清空', async () => {
      sharePicker.pickImagesFromSystemPicker
        .mockResolvedValueOnce({
          files: [new File(['a'], 'keep.jpg', { type: 'image/jpeg' })],
          truncatedCount: 15,
        })
        .mockResolvedValueOnce({ files: [], truncatedCount: 0 })
      api.uploadGalleryImage.mockResolvedValue({ doc_id: 'k1', asset_id: 'a1' })
      const host = mount()
      await flush()
      const button = await openImport(host)
      const albumInput = host.querySelector('[data-testid="gallery-album-input"]') as HTMLInputElement
      const inputClick = vi.spyOn(albumInput, 'click').mockImplementation(() => {})

      button.click()
      await flush()

      expect(inputClick).not.toHaveBeenCalled()
      expect(host.querySelector('[data-testid="gallery-pick-hint"]')?.textContent)
        .toContain('多选的 15 张未加入')

      // 下一次正常选择或取消后，旧的截断提示被清掉
      button.click()
      await flush()
      expect(inputClick).not.toHaveBeenCalled()
      expect(host.querySelector('[data-testid="gallery-pick-hint"]')).toBeNull()
    })

    it('系统照片选择器不可用时回退到原文件选择器', async () => {
      sharePicker.pickImagesFromSystemPicker.mockResolvedValueOnce(null)
      const host = mount()
      await flush()
      const button = await openImport(host)
      const albumInput = host.querySelector('[data-testid="gallery-album-input"]') as HTMLInputElement
      const inputClick = vi.spyOn(albumInput, 'click').mockImplementation(() => {})

      button.click()
      await flush()

      expect(inputClick).toHaveBeenCalledTimes(1)
    })
  })
})
