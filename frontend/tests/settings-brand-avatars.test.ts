import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  uploadBrandAvatar: vi.fn(async () => ({})),
  deleteBrandAvatar: vi.fn(async () => ({})),
  loadBrand: vi.fn(async () => {}),
  syncAvatarAsAppIcon: vi.fn(async () => true),
}))

vi.mock('../src/api/brand', () => ({
  getBrandConfig: vi.fn(),
  uploadBrandAvatar: mocks.uploadBrandAvatar,
  deleteBrandAvatar: mocks.deleteBrandAvatar,
}))
vi.mock('../src/stores/brand', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/stores/brand')>()
  return { ...actual, loadBrand: mocks.loadBrand }
})
vi.mock('../src/desktop/bridge', () => ({
  syncAvatarAsAppIcon: mocks.syncAvatarAsAppIcon,
}))

import SettingsBrandAvatarCard from '../src/views/settings/SettingsBrandAvatarCard.vue'
import { avatars, brand } from '../src/stores/brand'

let mounted: ReturnType<typeof createApp> | null = null

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(SettingsBrandAvatarCard)
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  await nextTick()
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
  await nextTick()
}

function selectFile(input: HTMLInputElement, file: File): void {
  Object.defineProperty(input, 'files', { value: [file], configurable: true })
  input.dispatchEvent(new Event('change'))
}

beforeEach(() => {
  mocks.uploadBrandAvatar.mockClear()
  mocks.deleteBrandAvatar.mockClear()
  mocks.loadBrand.mockClear()
  mocks.syncAvatarAsAppIcon.mockClear()
  brand.value = { ai_name: '小助手', user_name: '测试用户', app_title: '小助手' }
  avatars.value = { ai: null, user: null }
  vi.stubGlobal('URL', {
    ...URL,
    createObjectURL: vi.fn(() => 'blob:preview'),
    revokeObjectURL: vi.fn(),
  })
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('聊天头像设置', () => {
  it('选择 PNG 后保存 AI 头像并刷新品牌状态', async () => {
    const host = mount()
    const file = new File([new Uint8Array([137, 80, 78, 71])], 'ai.png', { type: 'image/png' })
    const input = host.querySelector('[data-testid="brand-avatar-file-input"]') as HTMLInputElement

    selectFile(input, file)
    await flush()
    expect(host.textContent).toContain('ai.png')
    avatars.value = { ai: 'http://backend.test/zero-头像.png', user: null }

    const save = host.querySelector('[data-testid="brand-avatar-save-ai"]') as HTMLButtonElement
    expect(save.disabled).toBe(false)
    save.click()
    await flush()

    expect(mocks.uploadBrandAvatar).toHaveBeenCalledWith('ai', file)
    expect(mocks.loadBrand).toHaveBeenCalled()
    expect(mocks.syncAvatarAsAppIcon).toHaveBeenCalledWith('http://backend.test/zero-头像.png')
    expect(host.textContent).toContain('AI 助手头像已更新')
  })

  it('拒绝非 PNG 文件且不发起上传', async () => {
    const host = mount()
    const file = new File(['x'], 'avatar.jpg', { type: 'image/jpeg' })
    const input = host.querySelector('[data-testid="brand-avatar-file-input"]') as HTMLInputElement

    selectFile(input, file)
    await flush()

    expect(host.textContent).toContain('请选择 PNG 格式的图片')
    const save = host.querySelector('[data-testid="brand-avatar-save-ai"]') as HTMLButtonElement
    expect(save.disabled).toBe(true)
    expect(mocks.uploadBrandAvatar).not.toHaveBeenCalled()
  })

})
