import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

vi.mock('../src/companion/runtime', () => ({
  CompanionRuntime: class {
    async load() {
      return null
    }
    dispose() {}
    setState() {}
    setEmotion() {}
    setMouth() {}
    lookAt() {}
    tap() {}
    tapAt() {
      return ''
    }
    resize() {}
  },
}))

import { apiRequest } from '../src/api/client'
import SettingsAppearancePage from '../src/views/settings/SettingsAppearancePage.vue'
import { disposeCompanion } from '../src/stores/companion'

const mockedRequest = vi.mocked(apiRequest)

const alphaSummary = {
  id: 'alpha',
  display_name: '阿尔法',
  model_entry: 'index.model3.json',
  active: true,
}
const betaSummary = {
  id: 'beta',
  display_name: '贝塔',
  model_entry: 'beta.model3.json',
  active: false,
}
const gammaSummary = {
  id: 'gamma',
  display_name: '伽马',
  model_entry: 'gamma.model3.json',
  active: false,
}

function descriptor(id: string, displayName: string, entry: string) {
  return {
    id,
    display_name: displayName,
    model_dir: id,
    model_entry: entry,
    canvas: { scale: 1, x: 0, y: 0 },
    params: { mouth_open: 'ParamMouthOpenY' },
    states: { idle: { group: 'Idle', index: 0 } },
    emotions: {},
    hit_areas: ['head'],
    model_url: `/companion/avatars/${id}/files/`,
  }
}

const descriptors: Record<string, ReturnType<typeof descriptor>> = {
  alpha: descriptor('alpha', '阿尔法', 'index.model3.json'),
  beta: descriptor('beta', '贝塔', 'beta.model3.json'),
  gamma: descriptor('gamma', '伽马', 'gamma.model3.json'),
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function mountPage(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(SettingsAppearancePage).mount(host)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 24; index += 1) await Promise.resolve()
}

function selectFile(host: HTMLElement, file: File): void {
  const input = host.querySelector('[data-testid="avatar-import-input"]') as HTMLInputElement
  Object.defineProperty(input, 'files', { value: [file], configurable: true })
  input.dispatchEvent(new Event('change'))
}

beforeEach(() => {
  mockedRequest.mockReset()
  ;(URL as unknown as { createObjectURL: unknown }).createObjectURL = vi.fn(() => 'blob:mock')
  ;(URL as unknown as { revokeObjectURL: unknown }).revokeObjectURL = vi.fn()
})

afterEach(() => {
  disposeCompanion()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

function mockList(getList: () => { active_avatar_id: string; avatars: unknown[] }) {
  mockedRequest.mockImplementation(async (method: string, path: string) => {
    if (method === 'GET' && path === 'companion/avatars') return getList()
    const match = /^companion\/avatars\/([a-z]+)$/.exec(path)
    if (method === 'GET' && match && descriptors[match[1]]) return descriptors[match[1]]
    throw new Error(`unexpected ${method} ${path}`)
  })
}

describe('SettingsAppearancePage 形象 ZIP 导入/导出/删除', () => {
  it('导入成功后刷新列表、提示成功且不自动切换当前形象', async () => {
    let listing = { active_avatar_id: 'alpha', avatars: [alphaSummary, betaSummary] }
    mockList(() => listing)
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      expect(String(url)).toContain('/companion/avatars/import')
      expect(init?.method).toBe('POST')
      expect(init?.body).toBeInstanceOf(FormData)
      listing = {
        active_avatar_id: 'alpha',
        avatars: [alphaSummary, betaSummary, gammaSummary],
      }
      return jsonResponse({ avatar: gammaSummary, active_avatar_id: 'alpha' }, 201)
    })
    vi.stubGlobal('fetch', fetchMock)

    const host = mountPage()
    await flush()
    selectFile(host, new File(['zip'], 'gamma.zip', { type: 'application/zip' }))
    await flush()

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(host.querySelector('[data-testid="avatar-import-notice"]')?.textContent).toContain(
      '已导入',
    )
    expect(host.querySelector('[data-testid="avatar-current"]')?.textContent).toContain('阿尔法')
    const selectedText = host.querySelector('[data-testid="avatar-preview"]')?.textContent ?? ''
    expect(selectedText).toContain('阿尔法')
    expect(
      mockedRequest.mock.calls.some(
        ([method, path]) => method === 'POST' && String(path).includes('activate'),
      ),
    ).toBe(false)
  })

  it('导入失败展示错误且当前形象保持', async () => {
    mockList(() => ({ active_avatar_id: 'alpha', avatars: [alphaSummary] }))
    const fetchMock = vi.fn(async () =>
      jsonResponse(
        { error: 'invalid_avatar_archive', detail: 'ZIP 压缩比异常（超过 100×）' },
        400,
      ),
    )
    vi.stubGlobal('fetch', fetchMock)

    const host = mountPage()
    await flush()
    selectFile(host, new File(['broken'], 'broken.zip', { type: 'application/zip' }))
    await flush()

    expect(host.querySelector('[data-testid="avatar-import-error"]')?.textContent).toContain(
      '压缩比异常',
    )
    expect(host.querySelector('[data-testid="avatar-current"]')?.textContent).toContain('阿尔法')
    expect(host.querySelector('[data-testid="avatar-import-notice"]')).toBeNull()
  })

  it('导出触发 ZIP 下载并进入可恢复状态', async () => {
    mockList(() => ({ active_avatar_id: 'alpha', avatars: [alphaSummary] }))
    const fetchMock = vi.fn(async () =>
      new Response(new Blob(['zip-bytes']), {
        status: 200,
        headers: { 'Content-Disposition': 'attachment; filename="alpha.zip"' },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)
    const createObjectURL = vi.mocked(
      (URL as unknown as { createObjectURL: (blob: Blob) => string }).createObjectURL,
    )
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {})

    const host = mountPage()
    await flush()
    const exportButton = host.querySelector(
      '[data-testid="avatar-export"]',
    ) as HTMLButtonElement
    expect(exportButton.disabled).toBe(false)
    exportButton.dispatchEvent(new Event('click'))
    await flush()

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String(fetchMock.mock.calls[0][0])).toContain('/companion/avatars/alpha/export')
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    expect(clickSpy).toHaveBeenCalledTimes(1)
    expect(exportButton.disabled).toBe(false)
    expect(host.querySelector('[data-testid="avatar-export-error"]')).toBeNull()
  })

  it('导出失败展示错误状态', async () => {
    mockList(() => ({ active_avatar_id: 'alpha', avatars: [alphaSummary] }))
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse({ error: 'avatar_not_found' }, 404)),
    )

    const host = mountPage()
    await flush()
    ;(host.querySelector('[data-testid="avatar-export"]') as HTMLButtonElement).dispatchEvent(
      new Event('click'),
    )
    await flush()

    expect(host.querySelector('[data-testid="avatar-export-error"]')?.textContent).toContain(
      '导出失败',
    )
  })

  it('删除非活动形象需二次确认，成功后刷新列表', async () => {
    let listing = { active_avatar_id: 'alpha', avatars: [alphaSummary, betaSummary] }
    mockList(() => listing)
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      expect(init?.method).toBe('DELETE')
      listing = { active_avatar_id: 'alpha', avatars: [alphaSummary] }
      return jsonResponse({ deleted: 'beta', active_avatar_id: 'alpha' })
    })
    vi.stubGlobal('fetch', fetchMock)

    const host = mountPage()
    await flush()
    ;(host.querySelector('[data-avatar-id="beta"]') as HTMLElement).dispatchEvent(
      new Event('click'),
    )
    await flush()

    const deleteButton = host.querySelector(
      '[data-testid="avatar-delete"]',
    ) as HTMLButtonElement
    expect(deleteButton.disabled).toBe(false)
    deleteButton.dispatchEvent(new Event('click'))
    await flush()

    expect(fetchMock).not.toHaveBeenCalled()
    expect(deleteButton.textContent).toContain('确认删除')

    deleteButton.dispatchEvent(new Event('click'))
    await flush()

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String(fetchMock.mock.calls[0][0])).toContain('/companion/avatars/beta')
    expect(host.querySelector('[data-avatar-id="beta"]')).toBeNull()
    expect(host.querySelector('[data-testid="avatar-current"]')?.textContent).toContain('阿尔法')
  })

  it('当前活动形象的删除按钮禁用且点击无效', async () => {
    mockList(() => ({ active_avatar_id: 'alpha', avatars: [alphaSummary, betaSummary] }))
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    const host = mountPage()
    await flush()

    const deleteButton = host.querySelector(
      '[data-testid="avatar-delete"]',
    ) as HTMLButtonElement
    expect(deleteButton.disabled).toBe(true)
    expect(host.querySelector('[data-testid="avatar-delete-protected"]')).not.toBeNull()
    deleteButton.dispatchEvent(new Event('click'))
    await flush()
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('删除失败（409 当前形象被后端拒绝）展示错误', async () => {
    mockList(() => ({ active_avatar_id: 'alpha', avatars: [alphaSummary, betaSummary] }))
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse({ error: 'avatar_in_use' }, 409)),
    )

    const host = mountPage()
    await flush()
    ;(host.querySelector('[data-avatar-id="beta"]') as HTMLElement).dispatchEvent(
      new Event('click'),
    )
    await flush()
    const deleteButton = host.querySelector(
      '[data-testid="avatar-delete"]',
    ) as HTMLButtonElement
    deleteButton.dispatchEvent(new Event('click'))
    await flush()
    deleteButton.dispatchEvent(new Event('click'))
    await flush()

    expect(host.querySelector('[data-testid="avatar-delete-error"]')?.textContent).toContain(
      'avatar_in_use',
    )
    expect(host.querySelector('[data-avatar-id="beta"]')).not.toBeNull()
  })
})
