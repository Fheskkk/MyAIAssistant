// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 图库页面的骨架行为：空态、网格渲染、多选批量条、最近删除与清空确认。
 * 只断言 DOM 上看得见的东西；业务口径由 gallery-store / gallery-format 的单测守护。
 */

const api = vi.hoisted(() => ({
  listGalleryItems: vi.fn(),
  listGalleryAlbums: vi.fn(),
  listGalleryTags: vi.fn(),
  getGalleryStorage: vi.fn(),
  getGalleryLibrary: vi.fn(),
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

vi.mock('../src/api/gallery', () => ({ GALLERY_LIBRARY: 'gallery', ...api }))
vi.mock('../src/api/assets', () => ({
  loadAssetUrl: vi.fn(async () => null),
  playAsset: vi.fn(async () => true),
  playingAssetId: { value: '' },
}))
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

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
  await new Promise((resolve) => setTimeout(resolve, 0))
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
    imports: [],
    viewMode: 'grid',
    albumFilter: '',
    tagFilter: '',
    keyword: '',
    storage: null,
    aiAccess: null,
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
  resetGallery()
  api.listGalleryItems.mockResolvedValue({
    items: [
      {
        doc_id: 'd1', asset_id: 'a1', filename: 'one.png', album_name: '旅行',
        caption_preview: '日落下的海面', tags: [{ name: '海' }],
      },
      { doc_id: 'd2', asset_id: 'a2', filename: 'two.png' },
    ],
    next_cursor: null,
    count: 2,
  })
  api.listGalleryAlbums.mockResolvedValue({ albums: [{ album_id: 'alb1', name: '旅行', item_count: 1 }], count: 1 })
  api.listGalleryTags.mockResolvedValue({ tags: [{ tag_id: 't1', name: '海', item_count: 1 }], count: 1 })
  api.getGalleryStorage.mockResolvedValue({
    items: 2, bytes: 2048, trash_items: 1, trash_bytes: 1024,
    albums: [], unfiled: { items: 1, bytes: 1024 },
  })
  api.getGalleryLibrary.mockResolvedValue({ library_id: 'gallery', ai_access: false, index: { state: 'ready' } })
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

  it('渲染网格条目，点开后进入详情', async () => {
    const host = mount()
    await flush()

    const cards = host.querySelectorAll('.gallery-card')
    expect(cards.length).toBe(2)
    ;(cards[0] as HTMLElement).click()
    await flush()

    expect(host.querySelector('.detail-sheet')).toBeTruthy()
    expect(host.querySelector('.detail-sheet')?.textContent).toContain('画面描述')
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
})
