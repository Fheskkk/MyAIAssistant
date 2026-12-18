// @vitest-environment jsdom

import { createApp, h, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 对话页与图库的交界：
 * - 顶栏图库入口（不新增底部页签）；
 * - 首次发图的「仅本轮」提示、音视频 415 文案；
 * - 聊天图片「存入图库」的三种结果（成功 / 已在图库 / 失败）。
 */

const tip = vi.hoisted(() => ({
  shouldShow: vi.fn(async () => true),
  mark: vi.fn(async () => {}),
}))
vi.mock('../src/gallery/tip', () => ({
  ONLY_THIS_TURN_TIP:
    '图片只在当轮对话里给 TA 看，不会自动进图库。想长期保存，点图片下方的「存入图库」。',
  shouldShowOnlyThisTurnTip: tip.shouldShow,
  markOnlyThisTurnTipSeen: tip.mark,
}))

const galleryApi = vi.hoisted(() => ({ referenceGalleryAsset: vi.fn() }))
vi.mock('../src/api/gallery', () => ({
  GALLERY_LIBRARY: 'gallery',
  referenceGalleryAsset: galleryApi.referenceGalleryAsset,
}))
vi.mock('../src/api/assets', () => ({
  loadAssetUrl: vi.fn(async () => 'blob:image'),
  playAsset: vi.fn(async () => true),
  playingAssetId: { value: '' },
}))
vi.mock('@capacitor/app', () => ({
  App: { addListener: vi.fn(async () => ({ remove: vi.fn(async () => {}) })) },
}))
vi.mock('../src/stores/brand', async () => {
  const { reactive } = await import('vue')
  return {
    loadBrand: vi.fn(),
    avatars: reactive({ ai: '', user: '' }),
    brand: reactive({ ai_name: 'AI', user_name: '我' }),
  }
})
vi.mock('../src/call', () => ({
  call: {
    state: { value: 'idle' },
    error: { value: '' },
    userText: { value: '' },
    assistantText: { value: '' },
    start: vi.fn(),
    stop: vi.fn(),
    interrupt: vi.fn(),
  },
}))

const chatApi = vi.hoisted(() => ({ sendImage: vi.fn(async () => {}) }))
vi.mock('../src/stores/chat', async () => {
  const { computed, reactive } = await import('vue')
  const chat = reactive({
    running: false,
    streaming: false,
    streamingText: '',
    status: 'open',
    banner: '',
    authError: false,
    currentSid: 's1',
    compatBlock: null,
    imageUploading: false,
    timeline: [],
    outbox: [],
    commandNotices: [],
    confirmCard: null,
    confirmBusy: false,
    confirmError: '',
    timelineHasMore: false,
  })
  return {
    chat,
    transcript: computed(() => []),
    sendImage: chatApi.sendImage,
    sendMessage: vi.fn(),
    stopCurrentRun: vi.fn(),
    retryFailed: vi.fn(),
    discardFailed: vi.fn(),
    dismissBanner: vi.fn(),
    dismissCommandNotice: vi.fn(),
    loadOlderTimeline: vi.fn(async () => false),
    respondConfirm: vi.fn(),
  }
})

import ChatView from '../src/views/ChatView.vue'
import MessageAttachments from '../src/components/MessageAttachments.vue'
import { ApiError } from '../src/api/client'
import { UNSUPPORTED_MEDIA_TEXT } from '../src/gallery/format'
import { chat } from '../src/stores/chat'

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
  await nextTick()
}

function mount(component: unknown, props: Record<string, unknown> = {}): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp({ render: () => h(component as never, props) }).mount(host)
  return host
}

function pickImage(host: HTMLElement, file: File): void {
  const input = host.querySelector<HTMLInputElement>('input[type="file"]')
  if (!input) throw new Error('找不到图片输入框')
  Object.defineProperty(input, 'files', { value: [file], configurable: true })
  input.dispatchEvent(new Event('change'))
}

beforeEach(() => {
  document.body.innerHTML = ''
  vi.clearAllMocks()
  chat.banner = ''
  tip.shouldShow.mockResolvedValue(true)
})

describe('对话页的图库入口', () => {
  it('顶栏有图库按钮，点击后由外层打开图库', async () => {
    let opened = false
    const host = mount(ChatView, { onOpenGallery: () => { opened = true } })
    await flush()

    const entry = host.querySelector<HTMLElement>('[data-testid="chat-gallery-entry"]')
    expect(entry).toBeTruthy()
    entry?.click()
    expect(opened).toBe(true)
  })
})

describe('首次发图提示与音视频拦截', () => {
  it('第一次发图提示「仅本轮」，并记下已提示', async () => {
    const host = mount(ChatView)
    await flush()

    pickImage(host, new File(['x'], 'a.png', { type: 'image/png' }))
    await flush()

    expect(chat.banner).toContain('不会自动进图库')
    expect(tip.mark).toHaveBeenCalledTimes(1)
    expect(chatApi.sendImage).toHaveBeenCalledTimes(1)
  })

  it('音视频不发出去，直接给 415 同一句文案', async () => {
    const host = mount(ChatView)
    await flush()

    pickImage(host, new File(['x'], 'a.mp4', { type: 'video/mp4' }))
    await flush()

    expect(chat.banner).toBe(UNSUPPORTED_MEDIA_TEXT)
    expect(chatApi.sendImage).not.toHaveBeenCalled()
  })
})

describe('聊天图片「存入图库」', () => {
  it('成功后在按钮上显示“已存入图库”，引用同一个 asset', async () => {
    galleryApi.referenceGalleryAsset.mockResolvedValue({ doc_id: 'd1', asset_id: 'a1' })
    const host = mount(MessageAttachments, { assets: ['a1'], kind: 'image' })
    await flush()

    const button = host.querySelector<HTMLElement>('[data-testid="chat-save-to-gallery"]')
    expect(button?.textContent).toContain('存入图库')
    button?.click()
    await flush()

    expect(galleryApi.referenceGalleryAsset).toHaveBeenCalledWith('a1')
    expect(host.querySelector('[data-testid="chat-save-to-gallery"]')?.textContent)
      .toContain('已存入图库')
  })

  it('重复收藏显示“已在图库”而不是报错', async () => {
    galleryApi.referenceGalleryAsset.mockRejectedValue(
      new ApiError('http', 409, '请求失败（HTTP 409）', 'item_exists', '这张图已在图库里'),
    )
    const host = mount(MessageAttachments, { assets: ['a1'], kind: 'image' })
    await flush()

    host.querySelector<HTMLElement>('[data-testid="chat-save-to-gallery"]')?.click()
    await flush()

    expect(host.querySelector('[data-testid="chat-save-to-gallery"]')?.textContent)
      .toContain('已在图库')
    expect(host.textContent).toContain('这张图已经在图库里了')
  })
})
