import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as knowledgeApi from '../src/api/knowledge'
import { ApiError } from '../src/api/client'
import SaveToGalleryButton from '../src/components/gallery/SaveToGalleryButton.vue'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return { ...actual, apiRequest: vi.fn() }
})

vi.mock('../src/api/knowledge', async () => {
  const actual = await vi.importActual<typeof import('../src/api/knowledge')>('../src/api/knowledge')
  return { ...actual, referenceGalleryAsset: vi.fn() }
})

const api = vi.mocked(knowledgeApi)

function mount(): { host: HTMLElement } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(SaveToGalleryButton, { assetId: 'ast_chat_1' }).mount(host)
  return { host }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
}

beforeEach(() => {
  vi.clearAllMocks()
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('聊天图片「存入图库」', () => {
  it('点击后引用同一 asset 入图库，并显示已存入', async () => {
    api.referenceGalleryAsset.mockResolvedValue({ item: { doc_id: 'kdoc_x' } as any })
    const { host } = mount()
    await flush()

    const button = host.querySelector('[data-testid="chat-save-to-gallery"]') as HTMLButtonElement
    expect(button.textContent).toContain('存入图库')
    expect(button.getAttribute('title')).toContain('长期保存')
    expect(button.getAttribute('data-asset-id')).toBe('ast_chat_1')

    button.click()
    await flush()

    expect(api.referenceGalleryAsset).toHaveBeenCalledWith('gallery', { asset_id: 'ast_chat_1' })
    expect(button.textContent).toContain('已存入图库')
    expect(button.disabled).toBe(true)
  })

  it('已在图库（409 item_exists）时不报错，显示已在图库', async () => {
    api.referenceGalleryAsset.mockRejectedValue(
      new ApiError('http', 409, '请求失败（HTTP 409）：item_exists', undefined, { error: 'item_exists' }),
    )
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="chat-save-to-gallery"]') as HTMLButtonElement).click()
    await flush()

    expect(host.textContent).toContain('已在图库')
    expect(host.textContent).toContain('已经在图库里了')
  })

  it('音视频（415）给出明确文案，不静默失败', async () => {
    api.referenceGalleryAsset.mockRejectedValue(
      new ApiError('http', 415, '请求失败（HTTP 415）：unsupported_media', undefined, {
        error: 'unsupported_media',
      }),
    )
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="chat-save-to-gallery"]') as HTMLButtonElement).click()
    await flush()

    expect(host.textContent).toContain('暂不支持音视频')
  })
})
