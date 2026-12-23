import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import {
  library,
  providers,
  roles,
  saveModelEnabled,
  type LibraryModel,
  type ModelProviderRow,
} from '../src/stores/modelAdmin'
import ModelSelector from '../src/components/ModelSelector.vue'
import ModelChannelsPanel from '../src/views/settings/ModelChannelsPanel.vue'
import ModelPurposesPanel from '../src/views/settings/ModelPurposesPanel.vue'

vi.mock('vue-router', () => ({
  useRoute: () => ({ name: 'chat' }),
}))

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

vi.mock('../src/views/settings/ChannelPullDialog.vue', () => ({
  default: { template: '<div data-testid="channel-pull-stub"></div>' },
}))
vi.mock('../src/views/settings/ModelEditorModal.vue', () => ({
  default: { template: '<div data-testid="model-editor-stub"></div>' },
}))
vi.mock('../src/views/settings/SpeechServiceCard.vue', () => ({
  default: { template: '<div data-testid="speech-card-stub"></div>' },
}))
vi.mock('../src/views/settings/ImageServiceCard.vue', () => ({
  default: { template: '<div data-testid="image-card-stub"></div>' },
}))
vi.mock('../src/views/settings/EmbeddingSpacesCard.vue', () => ({
  default: { template: '<div data-testid="embedding-card-stub"></div>' },
}))

const mockedRequest = vi.mocked(apiRequest)

function textModel(ref: string, enabled = true): LibraryModel {
  const slash = ref.indexOf('/')
  return {
    ref,
    provider: ref.slice(0, slash),
    model: ref.slice(slash + 1),
    category: '文本',
    input_modalities: ['文本'],
    output_modalities: ['文本'],
    price: { input: 1, output: 2, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
    enabled,
  }
}

function providerRow(name: string, extra: Partial<ModelProviderRow> = {}): ModelProviderRow {
  return {
    name,
    id: name,
    display_name: name,
    base_url: `https://${name}.test/v1`,
    api_key_set: true,
    enabled: true,
    health: { status: 'ok', errors: [] },
    ...extra,
  }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

function mount(component: unknown): { host: HTMLElement; app: ReturnType<typeof createApp> } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(component as never)
  app.mount(host)
  return { host, app }
}

beforeEach(() => {
  mockedRequest.mockReset()
  mockedRequest.mockResolvedValue({})
  providers.value = []
  library.value = []
  roles.value = {}
})

afterEach(() => {
  document.body.innerHTML = ''
})

// ------------------------------------------------------------ 渠道管理面板开关

describe('ModelChannelsPanel 渠道/模型启停', () => {
  it('显示真实 enabled；点击开关走 PUT 写面并在成功后更新界面', async () => {
    const state = {
      providers: [
        providerRow('dashscope', { enabled: false }),
      ] as unknown[],
      models: [
        {
          ...textModel('dashscope/qwen-off', false),
          price: { input: 1, output: 2, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
        },
      ] as unknown[],
    }
    const calls: Array<{ method: string; path: string; body?: unknown }> = []
    mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      calls.push({ method, path, body })
      if (method === 'GET' && path === 'config/providers') return { providers: state.providers }
      if (method === 'GET' && path === 'config/models') return { models: state.models }
      if (method === 'PUT' && path === 'config/providers/dashscope') {
        const enabled = (body as { enabled: boolean }).enabled
        state.providers = state.providers.map((item) => ({ ...(item as object), enabled }))
        return { status: 'ok' }
      }
      if (method === 'PUT' && path === 'config/models') {
        const payload = body as Record<string, unknown>
        const ref = `${payload.provider}/${payload.model}`
        state.models = state.models.map((item) => {
          const rec = item as { ref: string }
          return rec.ref === ref ? { ...rec, enabled: payload.enabled } : rec
        })
        return { status: 'ok' }
      }
      throw new Error(`unexpected ${method} ${path}`)
    })
    providers.value = state.providers as ModelProviderRow[]
    library.value = state.models as LibraryModel[]
    const { host, app } = mount(ModelChannelsPanel)
    await flush()

    const row = host.querySelector('[data-testid="model-channel-row"]') as HTMLElement
    expect(row.classList.contains('is-disabled')).toBe(true)
    expect(host.querySelector('[data-testid="channel-disabled-tag"]')?.textContent).toContain('已停用')
    const channelToggle = host.querySelector(
      '[data-testid="channel-enabled-toggle-dashscope"]',
    ) as HTMLButtonElement
    expect(channelToggle.getAttribute('aria-pressed')).toBe('false')
    expect(channelToggle.textContent).toContain('已停用')

    channelToggle.click()
    await flush()

    expect(calls).toContainEqual({
      method: 'PUT', path: 'config/providers/dashscope', body: { enabled: true },
    })
    const afterChannel = host.querySelector(
      '[data-testid="channel-enabled-toggle-dashscope"]',
    ) as HTMLButtonElement
    expect(afterChannel.getAttribute('aria-pressed')).toBe('true')
    expect(afterChannel.textContent).toContain('已启用')
    expect(providers.value[0].enabled).toBe(true)

    ;(host.querySelector('[data-testid="channel-models-toggle-dashscope"]') as HTMLButtonElement).click()
    await flush()
    const modelRow = host.querySelector('[data-model-ref="dashscope/qwen-off"]') as HTMLElement
    expect(modelRow.classList.contains('is-disabled')).toBe(true)
    expect(modelRow.querySelector('[data-testid="model-disabled-tag"]')?.textContent).toContain('已停用')
    const modelToggle = host.querySelector(
      '[data-testid="model-enabled-toggle-dashscope/qwen-off"]',
    ) as HTMLButtonElement
    expect(modelToggle.getAttribute('aria-pressed')).toBe('false')

    modelToggle.click()
    await flush()

    const modelPut = calls.find((call) => call.method === 'PUT' && call.path === 'config/models')
    expect(modelPut?.body).toEqual({
      provider: 'dashscope',
      model: 'qwen-off',
      category: '文本',
      input_modalities: ['文本'],
      output_modalities: ['文本'],
      price: { input: 1, output: 2, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
      enabled: true,
    })
    const afterModel = host.querySelector(
      '[data-testid="model-enabled-toggle-dashscope/qwen-off"]',
    ) as HTMLButtonElement
    expect(afterModel.getAttribute('aria-pressed')).toBe('true')
    expect(library.value[0].enabled).toBe(true)

    app.unmount()
  })

  it('启停写面失败时保留原状态并显示中文错误提示', async () => {
    providers.value = [providerRow('dashscope', { enabled: true })]
    library.value = [textModel('dashscope/qwen-max', true)]
    mockedRequest.mockRejectedValue(new Error('403 无权限'))
    const { host, app } = mount(ModelChannelsPanel)
    await flush()

    const channelToggle = host.querySelector(
      '[data-testid="channel-enabled-toggle-dashscope"]',
    ) as HTMLButtonElement
    channelToggle.click()
    await flush()

    expect(providers.value[0].enabled).toBe(true)
    expect(channelToggle.getAttribute('aria-pressed')).toBe('true')
    const channelError = host.querySelector(
      '[data-testid="channel-toggle-error-dashscope"]',
    )
    expect(channelError?.textContent).toContain('渠道没有停用成功')
    expect(channelError?.textContent).toContain('403 无权限')

    ;(host.querySelector('[data-testid="channel-models-toggle-dashscope"]') as HTMLButtonElement).click()
    await flush()
    const modelToggle = host.querySelector(
      '[data-testid="model-enabled-toggle-dashscope/qwen-max"]',
    ) as HTMLButtonElement
    modelToggle.click()
    await flush()

    expect(library.value[0].enabled).toBe(true)
    expect(modelToggle.getAttribute('aria-pressed')).toBe('true')
    const modelError = host.querySelector(
      '[data-testid="model-toggle-error-dashscope/qwen-max"]',
    )
    expect(modelError?.textContent).toContain('模型没有停用成功')
    expect(modelError?.textContent).toContain('403 无权限')

    app.unmount()
  })

  it('启停请求在途时同组所有开关禁用，完成后恢复', async () => {
    providers.value = [
      providerRow('alpha', { enabled: true }),
      providerRow('beta', { enabled: true }),
    ]
    library.value = [
      textModel('alpha/m-one', true),
      textModel('alpha/m-two', true),
    ]
    let releaseProvider: () => void = () => {}
    let releaseModel: () => void = () => {}
    let providerPending: Promise<void> | null = null
    let modelPending: Promise<void> | null = null
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'config/providers') return { providers: providers.value }
      if (method === 'GET' && path === 'config/models') return { models: library.value }
      if (method === 'PUT' && path === 'config/providers/alpha') {
        providerPending = new Promise<void>((resolve) => { releaseProvider = resolve })
        await providerPending
        return { status: 'ok' }
      }
      if (method === 'PUT' && path === 'config/models') {
        modelPending = new Promise<void>((resolve) => { releaseModel = resolve })
        await modelPending
        return { status: 'ok' }
      }
      throw new Error(`unexpected ${method} ${path}`)
    })
    const { host, app } = mount(ModelChannelsPanel)
    await flush()

    const alphaToggle = host.querySelector(
      '[data-testid="channel-enabled-toggle-alpha"]',
    ) as HTMLButtonElement
    const betaToggle = host.querySelector(
      '[data-testid="channel-enabled-toggle-beta"]',
    ) as HTMLButtonElement
    alphaToggle.click()
    await flush()
    expect(providerPending).not.toBeNull()
    expect(alphaToggle.disabled, '当前渠道开关在途禁用').toBe(true)
    expect(betaToggle.disabled, '同组其它渠道开关在途也禁用').toBe(true)
    releaseProvider()
    await flush()
    expect(
      (host.querySelector('[data-testid="channel-enabled-toggle-alpha"]') as HTMLButtonElement).disabled,
    ).toBe(false)
    expect(
      (host.querySelector('[data-testid="channel-enabled-toggle-beta"]') as HTMLButtonElement).disabled,
    ).toBe(false)

    ;(host.querySelector('[data-testid="channel-models-toggle-alpha"]') as HTMLButtonElement).click()
    await flush()
    const modelOne = host.querySelector(
      '[data-testid="model-enabled-toggle-alpha/m-one"]',
    ) as HTMLButtonElement
    modelOne.click()
    await flush()
    expect(modelPending).not.toBeNull()
    expect(
      (host.querySelector('[data-testid="model-enabled-toggle-alpha/m-one"]') as HTMLButtonElement).disabled,
      '当前模型开关在途禁用',
    ).toBe(true)
    expect(
      (host.querySelector('[data-testid="model-enabled-toggle-alpha/m-two"]') as HTMLButtonElement).disabled,
      '同组其它模型开关在途也禁用',
    ).toBe(true)
    releaseModel()
    await flush()
    expect(
      (host.querySelector('[data-testid="model-enabled-toggle-alpha/m-one"]') as HTMLButtonElement).disabled,
    ).toBe(false)
    expect(
      (host.querySelector('[data-testid="model-enabled-toggle-alpha/m-two"]') as HTMLButtonElement).disabled,
    ).toBe(false)

    app.unmount()
  })
})

describe('saveModelEnabled', () => {
  it('手工条目缺输入/输出模态时按分类默认模态提交，避免服务端 400', async () => {
    const requests: Array<{ method: string; path: string; body?: unknown }> = []
    mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      requests.push({ method, path, body })
      if (method === 'GET' && path === 'config/models') return { models: [] }
      if (method === 'PUT' && path === 'config/models') return { status: 'ok' }
      throw new Error(`unexpected ${method} ${path}`)
    })

    await saveModelEnabled({
      ...textModel('manual/visual', false),
      category: '视觉',
      input_modalities: [],
      output_modalities: [],
    }, true)

    const put = requests.find((call) => call.method === 'PUT')
    expect(put?.body).toEqual({
      provider: 'manual',
      model: 'visual',
      category: '视觉',
      input_modalities: ['文本', '图片'],
      output_modalities: ['文本'],
      price: { input: 1, output: 2, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
      enabled: true,
    })
  })
})

// ------------------------------------------------------------------ 顶栏选择器

describe('ModelSelector 停用项不可选', () => {
  function installSelectorApi(payload: {
    providers: unknown[]
    models: unknown[]
    roles: Record<string, string>
  }): void {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'PUT' && path.startsWith('config/roles/')) return {}
      if (path === 'config/models') return { models: payload.models }
      if (path === 'config/roles') return { roles: payload.roles }
      if (path === 'config/providers') return { providers: payload.providers }
      throw new Error(`unexpected ${method} ${path}`)
    })
  }

  async function openPanel(host: HTMLElement): Promise<void> {
    await flush()
    ;(host.querySelector('.ms-btn') as HTMLButtonElement).click()
    await flush()
  }

  it('停用渠道整组置灰、停用模型置灰不可选，当前绑定停用时给出原因', async () => {
    installSelectorApi({
      providers: [
        providerRow('alpha'),
        providerRow('beta', { enabled: false }),
      ],
      models: [
        textModel('alpha/chat-model', true),
        textModel('alpha/chat-off', false),
        textModel('beta/beta-chat', true),
      ],
      roles: { chat: 'alpha/chat-off' },
    })
    const { host, app } = mount(ModelSelector)
    await openPanel(host)

    const labels = [...host.querySelectorAll('.ms-group-label')].map((item) =>
      item.textContent?.replace(/\s+/g, ''))
    expect(labels).toEqual(['alpha', 'beta渠道已停用·不可用'])

    const off = [...host.querySelectorAll<HTMLButtonElement>('.ms-item')]
      .find((item) => item.textContent?.includes('chat-off'))
    expect(off?.disabled, '停用模型不可选').toBe(true)
    expect(off?.classList.contains('is-off')).toBe(true)
    expect(off?.textContent).toContain('已停用')
    const beta = [...host.querySelectorAll<HTMLButtonElement>('.ms-item')]
      .find((item) => item.textContent?.includes('beta-chat'))
    expect(beta?.disabled, '停用渠道整组不可选').toBe(true)

    const hint = host.querySelector('[data-testid="model-selector-disabled-current"]')
    expect(hint?.textContent).toContain('当前绑定的模型 alpha/chat-off 已停用')

    off?.click()
    await flush()
    expect(mockedRequest).not.toHaveBeenCalledWith('PUT', expect.anything(), expect.anything())

    app.unmount()
  })

  it('当前绑定所在渠道已停用时明确提示渠道停用', async () => {
    installSelectorApi({
      providers: [providerRow('alpha', { enabled: false })],
      models: [textModel('alpha/chat-model', true)],
      roles: { chat: 'alpha/chat-model' },
    })
    const { host, app } = mount(ModelSelector)
    await openPanel(host)

    const hint = host.querySelector('[data-testid="model-selector-disabled-current"]')
    expect(hint?.textContent).toContain('当前绑定的渠道 alpha 已停用')
    const item = [...host.querySelectorAll<HTMLButtonElement>('.ms-item')]
      .find((entry) => entry.textContent?.includes('chat-model'))
    expect(item?.disabled).toBe(true)

    app.unmount()
  })
})

// ------------------------------------------------------------------ 用途配置

describe('ModelPurposesPanel / RoleModelSelect 停用项不可选', () => {
  const purposeRequests: Array<{ method: string; path: string; body?: unknown }> = []

  beforeEach(() => {
    purposeRequests.length = 0
    mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      purposeRequests.push({ method, path, body })
      if (method === 'PUT' && path.startsWith('config/roles/')) return {}
      return {}
    })
  })

  it('当前绑定渠道停用给出警告；下拉里停用渠道/模型置灰不可选', async () => {
    providers.value = [
      providerRow('alpha', { enabled: false }),
      providerRow('beta'),
    ]
    library.value = [
      textModel('alpha/old-model', true),
      textModel('beta/ok-model', true),
      textModel('beta/off-model', false),
    ]
    roles.value = { chat: 'alpha/old-model' }
    const { host, app } = mount(ModelPurposesPanel)
    await flush()

    const alert = host.querySelector('[data-testid="purpose-disabled-alert-chat"]')
    expect(alert?.textContent).toContain('当前绑定的渠道 alpha 已停用')
    expect(alert?.textContent).toContain('去渠道管理')

    ;(host.querySelector('[data-testid="role-select-chat"]') as HTMLButtonElement).click()
    await flush()

    const channels = [...host.querySelectorAll<HTMLButtonElement>('.dd-channel')]
    const alpha = channels.find((item) => item.textContent?.includes('alpha'))
    const beta = channels.find((item) => item.textContent?.includes('beta'))
    expect(alpha?.disabled, '停用渠道不可选').toBe(true)
    expect(alpha?.classList.contains('is-off')).toBe(true)
    expect(alpha?.textContent).toContain('已停用')
    expect(beta?.disabled).toBe(false)

    beta?.click()
    await flush()
    const options = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')]
    const off = options.find((item) => item.textContent?.includes('off-model'))
    const ok = options.find((item) => item.textContent?.includes('ok-model'))
    expect(off?.disabled, '停用模型不可选').toBe(true)
    expect(off?.textContent).toContain('已停用')
    expect(ok?.disabled).toBe(false)

    off?.click()
    await flush()
    expect(purposeRequests.some((call) => call.method === 'PUT')).toBe(false)

    ok?.click()
    await flush()
    expect(purposeRequests).toContainEqual({
      method: 'PUT', path: 'config/roles/chat', body: { model: 'beta/ok-model' },
    })

    app.unmount()
  })

  it('当前绑定模型停用时给出警告并置灰当前选项', async () => {
    providers.value = [providerRow('beta')]
    library.value = [
      textModel('beta/ok-model', true),
      textModel('beta/off-model', false),
    ]
    roles.value = { chat: 'beta/off-model' }
    const { host, app } = mount(ModelPurposesPanel)
    await flush()

    const alert = host.querySelector('[data-testid="purpose-disabled-alert-chat"]')
    expect(alert?.textContent).toContain('当前绑定的模型 beta/off-model 已停用')

    ;(host.querySelector('[data-testid="role-select-chat"]') as HTMLButtonElement).click()
    await flush()
    const off = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')]
      .find((item) => item.textContent?.includes('off-model'))
    expect(off?.disabled).toBe(true)
    expect(off?.getAttribute('aria-selected')).toBe('true')
    expect(off?.textContent).toContain('已停用')

    app.unmount()
  })

  it('搜索只命中模型名后仍保留停用渠道/模型状态，不可选', async () => {
    providers.value = [
      providerRow('alpha', { enabled: false }),
      providerRow('beta'),
    ]
    library.value = [
      textModel('alpha/alpha-model', true),
      textModel('beta/beta-off', false),
      textModel('beta/beta-ok', true),
    ]
    roles.value = { chat: 'alpha/alpha-model' }
    const { host, app } = mount(ModelPurposesPanel)
    await flush()

    ;(host.querySelector('[data-testid="role-select-chat"]') as HTMLButtonElement).click()
    await flush()
    const search = host.querySelector('[data-testid="role-search-chat"]') as HTMLInputElement

    // 只命中模型名：属于停用渠道 alpha 的模型仍禁用、仍标已停用
    search.value = 'alpha-model'
    search.dispatchEvent(new Event('input'))
    await flush()
    const alphaChannel = [...host.querySelectorAll<HTMLButtonElement>('.dd-channel')]
      .find((item) => item.textContent?.includes('alpha'))
    expect(alphaChannel?.disabled, '搜索后停用渠道仍不可选').toBe(true)
    expect(alphaChannel?.classList.contains('is-off')).toBe(true)
    expect(alphaChannel?.textContent).toContain('已停用')
    const alphaOption = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')]
      .find((item) => item.textContent?.includes('alpha-model'))
    expect(alphaOption?.disabled, '搜索后停用渠道的模型仍不可选').toBe(true)
    expect(alphaOption?.classList.contains('is-off')).toBe(true)
    expect(alphaOption?.textContent).toContain('已停用')
    alphaOption?.click()
    await flush()
    expect(purposeRequests.some((call) => call.method === 'PUT')).toBe(false)

    // 只命中模型名：停用模型仍禁用、仍标已停用
    search.value = 'beta-off'
    search.dispatchEvent(new Event('input'))
    await flush()
    const betaChannel = [...host.querySelectorAll<HTMLButtonElement>('.dd-channel')]
      .find((item) => item.textContent?.includes('beta'))
    expect(betaChannel?.disabled).toBe(false)
    const offOption = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')]
      .find((item) => item.textContent?.includes('beta-off'))
    expect(offOption?.disabled, '搜索后停用模型仍不可选').toBe(true)
    expect(offOption?.classList.contains('is-off')).toBe(true)
    expect(offOption?.textContent).toContain('已停用')
    offOption?.click()
    await flush()
    expect(purposeRequests.some((call) => call.method === 'PUT')).toBe(false)

    app.unmount()
  })

  it('切换渠道后回车选中第一个可用模型（跳过停用首模型）', async () => {
    providers.value = [providerRow('alpha'), providerRow('beta')]
    library.value = [
      textModel('alpha/start-model', true),
      textModel('beta/off-first', false),
      textModel('beta/ok-second', true),
    ]
    roles.value = { chat: 'alpha/start-model' }
    const { host, app } = mount(ModelPurposesPanel)
    await flush()

    ;(host.querySelector('[data-testid="role-select-chat"]') as HTMLButtonElement).click()
    await flush()
    const betaChannel = [...host.querySelectorAll<HTMLButtonElement>('.dd-channel')]
      .find((item) => item.textContent?.includes('beta'))
    betaChannel?.click()
    await flush()
    const search = host.querySelector('[data-testid="role-search-chat"]') as HTMLInputElement
    search.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flush()

    expect(purposeRequests).toContainEqual({
      method: 'PUT', path: 'config/roles/chat', body: { model: 'beta/ok-second' },
    })

    app.unmount()
  })
})
