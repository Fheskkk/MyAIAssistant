import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import {
  channelPresets,
  channelPresetsReady,
  library,
  loadChannelPresets,
  loadProviders,
  providers,
  providersError,
  roles,
  type ModelProviderRow,
} from '../src/stores/modelAdmin'
import ModelChannelsPanel from '../src/views/settings/ModelChannelsPanel.vue'

vi.mock('../src/views/settings/ChannelPullDialog.vue', () => ({
  default: { template: '<div data-testid="channel-pull-stub"></div>' },
}))
vi.mock('../src/views/settings/ModelEditorModal.vue', () => ({
  default: { template: '<div data-testid="model-editor-stub"></div>' },
}))

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

const mockedRequest = vi.mocked(apiRequest)

function providerRow(overrides: Record<string, unknown> = {}): ModelProviderRow {
  return {
    name: 'kimi',
    id: 'kimi',
    display_name: 'Kimi 主力',
    base_url: 'https://api.moonshot.cn/v1',
    api_key_set: true,
    health: { status: 'ok', errors: [] },
    ...overrides,
  } as ModelProviderRow
}

function mountPanel(): { host: HTMLElement; app: ReturnType<typeof createApp> } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ModelChannelsPanel)
  app.mount(host)
  return { host, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
}

function input(host: HTMLElement, testid: string): HTMLInputElement {
  const found = host.querySelector<HTMLInputElement>(`[data-testid="${testid}"]`)
  if (!found) throw new Error(`找不到输入框「${testid}」`)
  return found
}

function fill(element: HTMLInputElement, value: string): void {
  element.value = value
  element.dispatchEvent(new Event('input'))
}

function footButton(host: HTMLElement, text: string): HTMLButtonElement {
  const found = [...host.querySelectorAll<HTMLButtonElement>('.mm-modal-foot button')]
    .find((button) => button.textContent?.includes(text))
  if (!found) throw new Error(`找不到按钮「${text}」`)
  return found
}

beforeEach(() => {
  mockedRequest.mockReset()
  providers.value = []
  providersError.value = ''
  library.value = []
  roles.value = {}
  channelPresets.value = []
  channelPresetsReady.value = false
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('渠道数据层：显示名兼容旧服务端', () => {
  it('旧服务端只给 name 时，display_name 与 id 都回落 name', async () => {
    mockedRequest.mockResolvedValue({
      providers: [{ name: 'openai', base_url: 'https://api.openai.com/v1', api_key_set: true }],
    })

    await loadProviders()

    expect(providers.value[0]).toMatchObject({
      name: 'openai',
      id: 'openai',
      display_name: 'openai',
      api_key_set: true,
    })
  })

  it('服务端给出 display_name 时按原值使用（支持中文），内部 ID 仍来自 name/id', async () => {
    mockedRequest.mockResolvedValue({
      providers: [{
        name: 'kimi', id: 'kimi', display_name: 'Kimi 主力',
        base_url: 'https://api.moonshot.cn/v1', api_key_set: true,
      }],
    })

    await loadProviders()

    expect(providers.value[0].display_name).toBe('Kimi 主力')
    expect(providers.value[0].name).toBe('kimi')
    expect(providers.value[0].id).toBe('kimi')
  })

  it('预设接口不可用（旧服务端 404）时降级为空表，不抛错', async () => {
    mockedRequest.mockRejectedValue(new Error('请求失败（HTTP 404）'))

    await expect(loadChannelPresets()).resolves.toBeUndefined()

    expect(channelPresets.value).toEqual([])
    expect(channelPresetsReady.value).toBe(true)
  })
})

describe('渠道列表：显示名与内部 ID', () => {
  it('列表只显示中文显示名，内部 ID 留在悬浮提示与测试 id 里', async () => {
    providers.value = [providerRow()]
    const { host, app } = mountPanel()
    await flush()

    const row = host.querySelector('[data-provider-id="kimi"]')
    expect(row?.textContent).toContain('Kimi 主力')
    expect(row?.textContent, '内部 ID 不做常驻副标题').not.toContain('kimi ·')
    const title = host.querySelector('.mm-ch-title')
    expect(title?.getAttribute('title')).toBe('Kimi 主力')
    expect(title?.getAttribute('title')).not.toContain('内部 ID')
    expect(host.querySelector('[data-testid="channel-models-toggle-kimi"]'), '测试 id 仍用内部 id').not.toBeNull()

    app.unmount()
  })

  it('旧配置没有显示名时列表回落显示内部 ID，不报错', async () => {
    providers.value = [{
      name: 'dashscope',
      base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      api_key_set: true,
      health: { status: 'ok', errors: [] },
    } as ModelProviderRow]
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelectorAll('[data-testid="model-channel-row"]')).toHaveLength(1)
    expect(host.querySelector('.mm-ch-title')?.textContent).toBe('dashscope')

    app.unmount()
  })

  it('显示名允许重名，重名时标题旁用内部 ID 消歧', async () => {
    providers.value = [
      providerRow(),
      providerRow({ name: 'kimi_2', id: 'kimi_2', base_url: 'https://api.moonshot.ai/v1' }),
    ]
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelectorAll('[data-testid="model-channel-row"]')).toHaveLength(2)
    const ids = [...host.querySelectorAll('.mm-ch-id')].map((item) => item.textContent?.replace(/\s/g, ''))
    expect(ids).toEqual(['·kimi', '·kimi_2'])
    expect(host.querySelectorAll('.mm-ch-title')[1].textContent).toBe('Kimi 主力')

    app.unmount()
  })
})

describe('编辑渠道：显示名', () => {
  it('只改显示名时请求体只有 display_name，改名后 id/密钥/健康/模型绑定不变', async () => {
    let rows = [providerRow({
      health: {
        status: 'error',
        errors: [{
          status: 'error',
          model: 'kimi-k3.1-pro',
          error_code: 'authentication_failed',
          message: 'invalid key',
        }],
      },
    })]
    library.value = [{
      ref: 'kimi/kimi-k3.1-pro',
      provider: 'kimi',
      model: 'kimi-k3.1-pro',
      category: '文本',
      input_modalities: ['文本'],
      output_modalities: ['文本'],
      price: { input: null, output: null, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
    }]
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'config/providers') return { providers: rows }
      if (method === 'GET' && path === 'config/models') return { models: library.value }
      if (method === 'PUT' && path === 'config/providers/kimi') {
        rows = [{ ...rows[0], display_name: '我的 Kimi' }]
        return {}
      }
      throw new Error(`unexpected ${method} ${path}`)
    })
    providers.value = rows
    const { host, app } = mountPanel()
    await flush()

    host.querySelector<HTMLButtonElement>('[aria-label="编辑"]')?.click()
    await nextTick()
    expect(input(host, 'channel-edit-display-name').value).toBe('Kimi 主力')

    fill(input(host, 'channel-edit-display-name'), '我的 Kimi')
    footButton(host, '保存').click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('PUT', 'config/providers/kimi', {
      display_name: '我的 Kimi',
    })
    const row = host.querySelector('[data-provider-id="kimi"]')
    expect(row?.textContent).toContain('我的 Kimi')
    expect(row?.textContent, '密钥状态不变').toContain('密钥已设')
    expect(row?.textContent, '健康状态不变').toContain('渠道异常')
    expect(host.querySelector('[data-testid="channel-models-toggle-kimi"]')).not.toBeNull()

    app.unmount()
  })

  it('显示名清空时提交空字符串，服务端回落内部 ID', async () => {
    const rows = [providerRow()]
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'config/providers') return { providers: rows }
      if (method === 'GET' && path === 'config/models') return { models: [] }
      if (method === 'PUT' && path === 'config/providers/kimi') return {}
      throw new Error(`unexpected ${method} ${path}`)
    })
    providers.value = rows
    const { host, app } = mountPanel()
    await flush()

    host.querySelector<HTMLButtonElement>('[aria-label="编辑"]')?.click()
    await nextTick()
    fill(input(host, 'channel-edit-display-name'), '   ')
    footButton(host, '保存').click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('PUT', 'config/providers/kimi', { display_name: '' })

    app.unmount()
  })

  it('显示名超长或含控制字符时前端拦截，不发请求', async () => {
    mockedRequest.mockResolvedValue({ providers: [providerRow()], models: [] })
    providers.value = [providerRow()]
    const { host, app } = mountPanel()
    await flush()

    host.querySelector<HTMLButtonElement>('[aria-label="编辑"]')?.click()
    await nextTick()

    fill(input(host, 'channel-edit-display-name'), 'x'.repeat(41))
    footButton(host, '保存').click()
    await nextTick()
    expect(host.querySelector('.mm-banner--err')?.textContent).toContain('最多 40')
    expect(mockedRequest).not.toHaveBeenCalledWith('PUT', expect.any(String), expect.anything())

    fill(input(host, 'channel-edit-display-name'), '制表\t符')
    footButton(host, '保存').click()
    await nextTick()
    expect(host.querySelector('.mm-banner--err')?.textContent).toContain('控制字符')

    app.unmount()
  })

  it('地址与密钥没改时不随显示名一起提交，避免多余热载', async () => {
    const rows = [providerRow()]
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'config/providers') return { providers: rows }
      if (method === 'GET' && path === 'config/models') return { models: [] }
      if (method === 'PUT' && path === 'config/providers/kimi') return {}
      throw new Error(`unexpected ${method} ${path}`)
    })
    providers.value = rows
    const { host, app } = mountPanel()
    await flush()

    host.querySelector<HTMLButtonElement>('[aria-label="编辑"]')?.click()
    await nextTick()
    fill(input(host, 'channel-edit-display-name'), 'Kimi 二号')
    footButton(host, '保存').click()
    await flush()

    const putCall = mockedRequest.mock.calls.find(([method]) => method === 'PUT')
    expect(putCall?.[2]).toEqual({ display_name: 'Kimi 二号' })
    expect(putCall?.[2]).not.toHaveProperty('base_url')
    expect(putCall?.[2]).not.toHaveProperty('name')
    expect(putCall?.[2]).not.toHaveProperty('id')
    expect(putCall?.[2]).not.toHaveProperty('api_key')

    app.unmount()
  })
})

describe('渠道数据层：并发读取与刷新失败', () => {
  it('同时触发两次渠道读取只发一次请求', async () => {
    let resolveRequest: (value: unknown) => void = () => {}
    mockedRequest.mockReturnValueOnce(new Promise((resolve) => {
      resolveRequest = resolve
    }))

    const first = loadProviders()
    const second = loadProviders()
    resolveRequest({
      providers: [{
        name: 'kimi', id: 'kimi', display_name: 'Kimi 主力',
        base_url: 'https://api.moonshot.cn/v1', api_key_set: true,
      }],
    })
    await Promise.all([first, second])

    expect(mockedRequest).toHaveBeenCalledTimes(1)
    expect(providers.value.map((row) => row.name)).toEqual(['kimi'])
  })

  it('刷新失败时保留已有渠道列表，只提示错误', async () => {
    providers.value = [providerRow()]
    mockedRequest.mockRejectedValueOnce(new Error('网络断开'))

    await loadProviders()

    expect(providers.value.map((row) => row.name)).toEqual(['kimi'])
    expect(providersError.value).toContain('网络断开')
  })
})
