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

function mountPage(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(SettingsAppearancePage).mount(host)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 14; index += 1) await Promise.resolve()
}

const listPayload = {
  active_avatar_id: 'alpha',
  avatars: [
    { id: 'alpha', display_name: '阿尔法', model_entry: 'index.model3.json', active: true },
    { id: 'beta', display_name: '贝塔', model_entry: 'beta.model3.json', active: false },
  ],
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

const alpha = descriptor('alpha', '阿尔法', 'index.model3.json')
const beta = descriptor('beta', '贝塔', 'beta.model3.json')

beforeEach(() => {
  mockedRequest.mockReset()
})

afterEach(() => {
  disposeCompanion()
  document.body.innerHTML = ''
})

describe('SettingsAppearancePage 形象目录', () => {
  it('展示后端形象列表并预览当前 descriptor', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/avatars') return listPayload
      if (method === 'GET' && path === 'companion/avatars/alpha') return alpha
      if (method === 'GET' && path === 'companion/avatars/beta') return beta
      throw new Error(`unexpected ${method} ${path}`)
    })

    const host = mountPage()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'companion/avatars')
    const text = host.textContent ?? ''
    expect(text).toContain('阿尔法')
    expect(text).toContain('贝塔')
    expect(host.querySelectorAll('[data-testid="avatar-item"]')).toHaveLength(2)
    expect(mockedRequest).toHaveBeenCalledWith('GET', 'companion/avatars/alpha')
    const preview = host.querySelector('[data-testid="avatar-preview"]')
    expect(preview?.textContent ?? '').toContain('/companion/avatars/alpha/files/')
  })

  it('展示 VTS 能力统计与未支持项', async () => {
    const vts = {
      ...alpha,
      capabilities: [
        { id: 'vts:a', kind: 'expression_toggle', name: '表情 A' },
        { id: 'vts:b', kind: 'expression_toggle', name: '表情 B', supported: false },
        { id: 'vts:act', kind: 'action', name: '动作', group: 'Actions', index: 0 },
      ],
      source: {
        type: 'vts',
        warnings: [{ id: 'vts:b', name: '表情 B', reason: 'unsupported_blend:Multiply' }],
      },
    }
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/avatars') return listPayload
      if (method === 'GET' && path === 'companion/avatars/alpha') return vts
      if (method === 'GET' && path === 'companion/avatars/beta') return beta
      throw new Error(`unexpected ${method} ${path}`)
    })

    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="avatar-capability-summary"]')?.textContent)
      .toContain('2 个表情、1 个动作')
    expect(host.querySelector('[data-testid="avatar-capability-summary"]')?.textContent)
      .toContain('1 个表情含暂不支持')
    expect(host.querySelector('[data-testid="avatar-import-warning"]')?.textContent)
      .toContain('unsupported_blend:Multiply')
  })

  it('点击预览其他形象并切换到该形象', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/avatars') return listPayload
      if (method === 'GET' && path === 'companion/avatars/alpha') return alpha
      if (method === 'GET' && path === 'companion/avatars/beta') return beta
      if (method === 'POST' && path === 'companion/avatars/beta/activate') {
        return { active_avatar_id: 'beta', descriptor: beta }
      }
      throw new Error(`unexpected ${method} ${path}`)
    })

    const host = mountPage()
    await flush()

    const betaItem = host.querySelector('[data-avatar-id="beta"]') as HTMLElement
    betaItem.dispatchEvent(new Event('click'))
    await flush()
    expect(mockedRequest).toHaveBeenCalledWith('GET', 'companion/avatars/beta')
    expect(host.querySelector('[data-testid="avatar-preview"]')?.textContent).toContain(
      'beta.model3.json',
    )

    const switchButton = host.querySelector(
      '[data-testid="avatar-switch"]',
    ) as HTMLButtonElement
    switchButton.dispatchEvent(new Event('click'))
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'companion/avatars/beta/activate')
    expect(host.querySelector('[data-testid="avatar-current"]')?.textContent).toContain('贝塔')
  })

  it('列表为空与加载失败都有明确状态', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/default-avatar/status') {
        return { state: 'ready' }
      }
      if (method === 'GET' && path === 'companion/avatars') {
        return { active_avatar_id: '', avatars: [] }
      }
      throw new Error(`unexpected ${method} ${path}`)
    })
    let host = mountPage()
    await flush()
    expect(host.querySelector('[data-testid="avatar-empty"]')).not.toBeNull()
    document.body.innerHTML = ''

    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/default-avatar/status') {
        return { state: 'ready' }
      }
      if (method === 'GET' && path === 'companion/avatars') {
        throw new Error('请求失败（HTTP 500）')
      }
      throw new Error(`unexpected ${method} ${path}`)
    })
    host = mountPage()
    await flush()
    expect(host.querySelector('[data-testid="avatar-error"]')?.textContent).toContain(
      'HTTP 500',
    )
  })

  it('桌面壳下展示形象显隐开关，并与托盘可见性广播同步', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/avatars') return listPayload
      if (method === 'GET' && path === 'companion/avatars/alpha') return alpha
      if (method === 'GET' && path === 'companion/avatars/beta') return beta
      throw new Error(`unexpected ${method} ${path}`)
    })

    const invoke = vi.fn(async (command: string, args?: Record<string, unknown>) => {
      if (command === 'overlay_get_visible') return true
      if (command === 'overlay_set_visible') return args?.visible === true
      return null
    })
    let emitVisibility: ((event: { payload: boolean }) => void) | null = null
    const listen = vi.fn(
      async (_event: string, handler: (event: { payload: boolean }) => void) => {
        emitVisibility = handler
        return () => {
          emitVisibility = null
        }
      },
    )
    const tauriWindow = window as unknown as { __TAURI__?: unknown }
    tauriWindow.__TAURI__ = { core: { invoke }, event: { listen } }

    try {
      const host = mountPage()
      await flush()

      const toggle = host.querySelector(
        '[data-testid="avatar-visible-toggle"]',
      ) as HTMLButtonElement
      expect(toggle).not.toBeNull()
      expect(toggle.getAttribute('aria-checked')).toBe('true')

      toggle.dispatchEvent(new Event('click'))
      await flush()
      expect(invoke).toHaveBeenCalledWith('overlay_set_visible', { visible: false })
      expect(toggle.getAttribute('aria-checked')).toBe('false')

      // 托盘/右键隐藏等壳侧路径 → 广播回设置页开关
      emitVisibility?.({ payload: true })
      await flush()
      expect(toggle.getAttribute('aria-checked')).toBe('true')
    } finally {
      delete tauriWindow.__TAURI__
    }
  })

  it('确认后将当前 AI 头像提交给桌面壳并自动重启，取消则不执行', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/avatars') return listPayload
      if (method === 'GET' && path === 'companion/avatars/alpha') return alpha
      if (method === 'GET' && path === 'companion/avatars/beta') return beta
      throw new Error(`unexpected ${method} ${path}`)
    })
    const { avatars: brandAvatars } = await import('../src/stores/brand')
    brandAvatars.value = { ai: 'http://assistant.test/日和-头像.png', user: null }
    const invoke = vi.fn(async (command: string) => {
      if (command === 'overlay_get_visible') return true
      if (command === 'app_icon_set_from_avatar') return null
      return null
    })
    const fetchMock = vi.fn(async () => new Response(new Uint8Array([137, 80, 78, 71])))
    vi.stubGlobal('fetch', fetchMock)
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const tauriWindow = window as unknown as { __TAURI__?: unknown }
    tauriWindow.__TAURI__ = { core: { invoke } }

    try {
      const host = mountPage()
      await flush()
      const applyButton = host.querySelector(
        '[data-testid="apply-avatar-app-icon"]',
      ) as HTMLButtonElement
      expect(applyButton).not.toBeNull()
      expect(applyButton.disabled).toBe(false)

      applyButton.dispatchEvent(new Event('click'))
      await flush()
      expect(confirm).toHaveBeenCalledWith(expect.stringContaining('自动重启'))
      expect(fetchMock).not.toHaveBeenCalled()
      expect(invoke).not.toHaveBeenCalledWith(
        'app_icon_set_from_avatar',
        expect.anything(),
      )

      confirm.mockReturnValue(true)
      applyButton.dispatchEvent(new Event('click'))
      await flush()
      expect(fetchMock).toHaveBeenCalledWith(
        'http://assistant.test/日和-头像.png',
        expect.objectContaining({ cache: 'no-store' }),
      )
      expect(invoke).toHaveBeenCalledWith('app_icon_set_from_avatar', {
        bytes: [137, 80, 78, 71],
      })
    } finally {
      confirm.mockRestore()
      vi.unstubAllGlobals()
      delete tauriWindow.__TAURI__
      brandAvatars.value = { ai: null, user: null }
    }
  })

  it('头像读取失败时显示错误且不调用保存与重启命令', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/avatars') return listPayload
      if (method === 'GET' && path === 'companion/avatars/alpha') return alpha
      throw new Error(`unexpected ${method} ${path}`)
    })
    const { avatars: brandAvatars } = await import('../src/stores/brand')
    brandAvatars.value = { ai: 'http://assistant.test/日和-头像.png', user: null }
    const invoke = vi.fn(async (command: string) => {
      if (command === 'overlay_get_visible') return true
      return null
    })
    vi.stubGlobal('fetch', vi.fn(async () => new Response('missing', { status: 404 })))
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const tauriWindow = window as unknown as { __TAURI__?: unknown }
    tauriWindow.__TAURI__ = { core: { invoke } }

    try {
      const host = mountPage()
      await flush()
      const applyButton = host.querySelector(
        '[data-testid="apply-avatar-app-icon"]',
      ) as HTMLButtonElement
      applyButton.dispatchEvent(new Event('click'))
      await flush()

      expect(invoke).not.toHaveBeenCalledWith(
        'app_icon_set_from_avatar',
        expect.anything(),
      )
      expect(host.querySelector('[data-testid="app-icon-error"]')?.textContent).toContain(
        '应用未重启',
      )
    } finally {
      vi.unstubAllGlobals()
      vi.restoreAllMocks()
      delete tauriWindow.__TAURI__
      brandAvatars.value = { ai: null, user: null }
    }
  })

  it('形象详情展示作者、许可与来源链接，缺失时给出明确说明', async () => {
    const licensed = {
      ...alpha,
      author: 'Live2D Inc.',
      license: 'Live2D Sample Model License',
      license_url: 'https://example.com/license',
      source_url: 'https://example.com/hiyori',
    }
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/default-avatar/status') {
        return { state: 'ready' }
      }
      if (method === 'GET' && path === 'companion/avatars') return listPayload
      if (method === 'GET' && path === 'companion/avatars/alpha') return licensed
      if (method === 'GET' && path === 'companion/avatars/beta') return beta
      throw new Error(`unexpected ${method} ${path}`)
    })

    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="avatar-attribution-author"]')?.textContent)
      .toContain('Live2D Inc.')
    expect(host.querySelector('[data-testid="avatar-attribution-license"]')?.textContent)
      .toContain('Live2D Sample Model License')
    const licenseLink = host.querySelector(
      '[data-testid="avatar-attribution-license-link"] a',
    ) as HTMLAnchorElement
    expect(licenseLink.getAttribute('href')).toBe('https://example.com/license')
    expect(licenseLink.getAttribute('rel')).toBe('noopener noreferrer')
    const sourceLink = host.querySelector(
      '[data-testid="avatar-attribution-source"] a',
    ) as HTMLAnchorElement
    expect(sourceLink.getAttribute('href')).toBe('https://example.com/hiyori')

    document.body.innerHTML = ''
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'companion/default-avatar/status') {
        return { state: 'ready' }
      }
      if (method === 'GET' && path === 'companion/avatars') return listPayload
      if (method === 'GET' && path === 'companion/avatars/alpha') return alpha
      if (method === 'GET' && path === 'companion/avatars/beta') return beta
      throw new Error(`unexpected ${method} ${path}`)
    })
    const emptyHost = mountPage()
    await flush()
    expect(emptyHost.querySelector('[data-testid="avatar-attribution-empty"]')?.textContent)
      .toContain('未提供作者与许可信息')
  })
})
