import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import {
  channelPresets,
  channelPresetsReady,
  library,
  providers,
  registryVendors,
} from '../src/stores/modelAdmin'
import ChannelPullDialog from '../src/views/settings/ChannelPullDialog.vue'

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

const mockedRequest = vi.mocked(apiRequest)

const PRESET_PAYLOAD = {
  schema_version: 1,
  presets: [
    {
      id: 'kimi',
      label: 'Kimi API',
      vendor: 'moonshot',
      base_url: 'https://api.moonshot.cn/v1',
      auth: 'bearer',
      model_list: {
        strategy: 'api',
        endpoint: '/v1/models',
        models: ['kimi-k3.1-pro'],
        confirmed: true,
      },
    },
    {
      id: 'kimi_code',
      label: 'Kimi Code',
      vendor: 'moonshot',
      base_url: 'https://api.kimi.com/coding/v1',
      auth: 'bearer',
      model_list: { strategy: 'manual', endpoint: null, models: [], confirmed: false },
    },
    {
      id: 'deepseek',
      label: 'DeepSeek API',
      vendor: 'deepseek',
      base_url: 'https://api.deepseek.com',
      auth: 'bearer',
      model_list: {
        strategy: 'api', endpoint: '/models', models: ['deepseek-flash'], confirmed: true,
      },
    },
    {
      id: 'qwen',
      label: 'Qwen API',
      vendor: 'alibaba',
      base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      auth: 'bearer',
      model_list: {
        strategy: 'manual',
        endpoint: null,
        models: ['qwen3.7-plus', 'qwen3.6-plus'],
        confirmed: false,
      },
    },
    {
      id: 'qwen_coding',
      label: 'Qwen Coding',
      vendor: 'alibaba',
      base_url: 'https://coding.dashscope.aliyuncs.com/v1',
      auth: 'bearer',
      model_list: { strategy: 'manual', endpoint: null, models: [], confirmed: false },
    },
    {
      id: 'glm',
      label: 'GLM API',
      vendor: 'zhipu',
      base_url: 'https://open.bigmodel.cn/api/paas/v4',
      auth: 'bearer',
      model_list: { strategy: 'manual', endpoint: null, models: ['glm-5.4'], confirmed: false },
    },
    {
      id: 'glm_coding',
      label: 'GLM Coding',
      vendor: 'zhipu',
      base_url: 'https://open.bigmodel.cn/api/coding/paas/v4',
      auth: 'bearer',
      model_list: { strategy: 'manual', endpoint: null, models: [], confirmed: false },
    },
  ],
}

interface ApiOptions {
  failPresets?: boolean
  failModels?: boolean
  models?: string[]
  lookupResult?: Record<string, unknown>
}

function installApi(options: ApiOptions = {}): void {
  mockedRequest.mockImplementation(async (method: string, path: string) => {
    if (method === 'GET' && path === 'config/channel-presets') {
      if (options.failPresets) throw new Error('请求失败（HTTP 404）')
      return PRESET_PAYLOAD
    }
    if (method === 'GET' && path === 'config/providers') return { providers: [] }
    if (method === 'GET' && path.endsWith('/models')) {
      if (options.failModels) throw new Error('上游返回 404')
      return { models: options.models ?? ['kimi-k3.1-pro'] }
    }
    if (method === 'POST' && path === 'config/providers') return {}
    if (method === 'POST' && path === 'config/models/lookup-prices') {
      return options.lookupResult ?? { source: 'models.dev', available: true, prices: {}, missing: [] }
    }
    if (method === 'GET' && path === 'config/models') return { models: [] }
    if (method === 'PUT' && path === 'config/models') return {}
    throw new Error(`unexpected ${method} ${path}`)
  })
}

function mountDialog(props: Record<string, unknown> = {}): { host: HTMLElement; app: ReturnType<typeof createApp> } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ChannelPullDialog, props)
  app.mount(host)
  return { host, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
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

function card(host: HTMLElement, key: string): HTMLButtonElement {
  const found = host.querySelector<HTMLButtonElement>(`[data-testid="channel-preset-${key}"]`)
  if (!found) throw new Error(`找不到预设卡「${key}」`)
  return found
}

function cardKeys(host: HTMLElement): (string | null)[] {
  return [...host.querySelectorAll('.mm-preset-card')].map((item) => item.getAttribute('data-testid'))
}

function anyButton(host: HTMLElement, text: string): HTMLButtonElement {
  const found = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find((button) => button.textContent?.includes(text))
  if (!found) throw new Error(`找不到按钮「${text}」`)
  return found
}

function footButton(host: HTMLElement, text: string): HTMLButtonElement {
  const found = [...host.querySelectorAll<HTMLButtonElement>('.mm-modal-foot button')]
    .find((button) => button.textContent?.includes(text))
  if (!found) throw new Error(`找不到按钮「${text}」`)
  return found
}

beforeEach(() => {
  mockedRequest.mockReset()
  channelPresets.value = []
  channelPresetsReady.value = false
  providers.value = []
  registryVendors.value = []
  library.value = []
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('添加渠道的厂商预设', () => {
  it('预设卡自定义固定第一，随后按服务端顺序；点 Kimi 自动填 ID、显示名与地址', async () => {
    installApi()
    const { host, app } = mountDialog()
    await flush()

    expect(cardKeys(host), '自定义第一，服务端顺序即展示顺序').toEqual([
      'channel-preset-custom',
      'channel-preset-kimi',
      'channel-preset-kimi_code',
      'channel-preset-deepseek',
      'channel-preset-qwen',
      'channel-preset-qwen_coding',
      'channel-preset-glm',
      'channel-preset-glm_coding',
    ])

    card(host, 'kimi').click()
    await nextTick()
    expect(input(host, 'channel-form-id').value).toBe('kimi')
    expect(input(host, 'channel-form-display-name').value).toBe('Kimi API')
    expect(input(host, 'channel-form-base-url').value).toBe('https://api.moonshot.cn/v1')

    // 用户只填 Key → 保存并拉取；显示名随请求提交（不传 name/id 之外的引用键）
    fill(input(host, 'channel-form-api-key'), 'sk-kimi-secret')
    footButton(host, '保存并拉取模型').click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'config/providers', {
      name: 'kimi',
      base_url: 'https://api.moonshot.cn/v1',
      api_key: 'sk-kimi-secret',
      display_name: 'Kimi API',
      billing: 'api',
    })
    expect(mockedRequest, 'strategy=api 才自动拉取模型').toHaveBeenCalledWith(
      'GET',
      'config/providers/kimi/models',
    )

    app.unmount()
  })

  it('预设 ID 已被占用时自动加序号，不覆盖已有渠道', async () => {
    providers.value = [{
      name: 'kimi', id: 'kimi', display_name: 'Kimi 旧', base_url: 'https://old.test/v1',
      api_key_set: true, health: { status: 'ok', errors: [] },
    }]
    installApi()
    const { host, app } = mountDialog()
    await flush()

    card(host, 'kimi').click()
    await nextTick()
    expect(input(host, 'channel-form-id').value).toBe('kimi_2')

    app.unmount()
  })

  it('旧服务端没有预设接口时退回服务商注册表，卡片仍保持自定义第一', async () => {
    registryVendors.value = [
      { id: 'openai', display: 'OpenAI', base_url_shape: 'https://api.openai.com/v1' },
      { id: 'generic', display: '通用形态', base_url_shape: null },
    ]
    installApi({ failPresets: true })
    const { host, app } = mountDialog()
    await flush()

    expect(cardKeys(host)).toEqual(['channel-preset-custom', 'channel-preset-openai'])
    card(host, 'openai').click()
    await nextTick()
    expect(input(host, 'channel-form-id').value).toBe('openai')
    expect(input(host, 'channel-form-display-name').value).toBe('OpenAI')
    expect(input(host, 'channel-form-base-url').value).toBe('https://api.openai.com/v1')

    app.unmount()
  })

  it('预设与注册表都取不到时只留自定义卡并给出说明，仍可手填新建', async () => {
    installApi({ failPresets: true })
    const { host, app } = mountDialog()
    await flush()

    expect(cardKeys(host)).toEqual(['channel-preset-custom'])
    const hint = host.querySelector('[data-testid="vendor-presets-empty"]')
    expect(hint?.textContent).toContain('预设清单暂不可用')

    fill(input(host, 'channel-form-id'), 'siliconflow')
    fill(input(host, 'channel-form-base-url'), 'https://api.siliconflow.cn/v1')
    fill(input(host, 'channel-form-api-key'), 'sk-test')
    footButton(host, '仅保存渠道').click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'config/providers', {
      name: 'siliconflow',
      base_url: 'https://api.siliconflow.cn/v1',
      api_key: 'sk-test',
      billing: 'api',
    })

    app.unmount()
  })
})

describe('模型选择策略', () => {
  it('strategy=manual 且 endpoint=null 时不盲试拉取，直接给候选与手填入口', async () => {
    installApi()
    const { host, app } = mountDialog()
    await flush()

    card(host, 'qwen').click()
    await nextTick()
    fill(input(host, 'channel-form-api-key'), 'sk-qwen')
    footButton(host, '保存并拉取模型').click()
    await flush()

    const modelCalls = mockedRequest.mock.calls.filter(
      ([method, path]) => method === 'GET' && String(path).endsWith('/models'),
    )
    expect(modelCalls, 'endpoint=null 的预设不应盲试模型列表接口').toHaveLength(0)
    expect(host.textContent).toContain('qwen3.7-plus')
    expect(host.querySelector('.mm-custom-add input'), '保留手填模型名入口').not.toBeNull()

    app.unmount()
  })

  it('拉取失败时用预设候选兜底，并保留手填模型名入口', async () => {
    installApi({ failModels: true })
    const { host, app } = mountDialog()
    await flush()

    card(host, 'kimi').click()
    await nextTick()
    fill(input(host, 'channel-form-api-key'), 'sk-kimi')
    footButton(host, '保存并拉取模型').click()
    await flush()

    expect(host.textContent).toContain('拉取失败')
    expect(host.textContent).toContain('kimi-k3.1-pro')
    expect(host.querySelector('.mm-custom-add input')).not.toBeNull()

    app.unmount()
  })
})

describe('套餐预设与 API 平铺', () => {
  it('套餐是普通预设卡：没有高级折叠与确认门槛，只写事实说明', async () => {
    installApi()
    const { host, app } = mountDialog()
    await flush()

    expect(host.querySelector('[data-testid="channel-advanced-plans"]'), '不再有高级折叠区').toBeNull()
    expect(host.querySelector('[data-testid="channel-plan-confirm"]'), '不再需要勾选确认').toBeNull()
    expect(host.textContent).not.toContain('不推荐')
    expect(host.textContent).not.toContain('高级')
    expect(host.querySelectorAll('.mm-preset-meta, .mm-preset-note'), '预设卡不带说明文字').toHaveLength(0)
    expect(card(host, 'kimi_code').textContent).toContain('Kimi Code')
    expect(card(host, 'kimi_code').textContent).toContain('https://api.kimi.com/coding/v1')

    card(host, 'kimi_code').click()
    await nextTick()
    expect(input(host, 'channel-form-id').value).toBe('kimi_code')
    expect(input(host, 'channel-form-display-name').value).toBe('Kimi Code')
    expect(input(host, 'channel-form-base-url').value).toBe('https://api.kimi.com/coding/v1')

    app.unmount()
  })

  it('套餐端点只给手填模型入口，不盲试拉取', async () => {
    installApi()
    const { host, app } = mountDialog()
    await flush()

    card(host, 'glm_coding').click()
    await nextTick()
    fill(input(host, 'channel-form-api-key'), 'sk-glm-plan')
    footButton(host, '保存并拉取模型').click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'config/providers', {
      name: 'glm_coding',
      base_url: 'https://open.bigmodel.cn/api/coding/paas/v4',
      api_key: 'sk-glm-plan',
      display_name: 'GLM Coding',
      billing: 'plan',
    })
    const modelCalls = mockedRequest.mock.calls.filter(
      ([method, path]) => method === 'GET' && String(path).endsWith('/models'),
    )
    expect(modelCalls, 'strategy=manual 的套餐不应拉取模型').toHaveLength(0)
    expect(host.querySelector('.mm-custom-add input'), '仍保留手填模型名入口').not.toBeNull()

    app.unmount()
  })
})

describe('参考价自动填入与套餐渠道', () => {
  const deepseekRow = {
    name: 'deepseek', id: 'deepseek', display_name: 'DeepSeek API',
    base_url: 'https://api.deepseek.com', api_key_set: true,
    billing: 'api' as const, health: { status: 'ok' as const, errors: [] },
  }

  it('拉取模型进入确认页时自动填入参考价（美元+谷时价），保存时随模型写入', async () => {
    providers.value = [deepseekRow]
    installApi({
      models: ['deepseek-v4-pro'],
      lookupResult: {
        source: 'models.dev', available: true, matched_provider: 'deepseek',
        prices: {
          'deepseek-v4-pro': {
            currency: 'USD',
            price: { input: 1.32, output: 3.96, cache_hit_5m: 0.044 },
            off_peak: { input: 0.66, output: 1.98, cache_hit_5m: 0.022 },
          },
        },
        missing: [],
      },
    })
    const saved: Record<string, unknown>[] = []
    const base = mockedRequest.getMockImplementation()!
    mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      if (method === 'PUT' && path === 'config/models') {
        saved.push(body as Record<string, unknown>)
        return {}
      }
      return base(method, path, body)
    })

    const { host, app } = mountDialog({ provider: deepseekRow })
    await flush()

    anyButton(host, '全选可用').click()
    await nextTick()
    footButton(host, '下一步').click()
    await flush()

    expect(host.querySelector('[data-testid="pull-price-lookup-note"]')?.textContent)
      .toContain('自动填入 1 个模型')
    const priceInput = input(host, 'draft-price-deepseek-v4-pro-input')
    expect(priceInput.value).toBe('1.32')
    expect(input(host, 'draft-price-deepseek-v4-pro-output').value).toBe('3.96')
    const currency = host.querySelector<HTMLSelectElement>('[data-testid="draft-currency-deepseek-v4-pro"]')
    expect(currency?.value).toBe('USD')

    footButton(host, '添加 1 个模型').click()
    await flush()

    expect(saved).toHaveLength(1)
    const price = saved[0].price as Record<string, unknown>
    expect(price.currency).toBe('USD')
    expect(price.input).toBe(1.32)
    expect((price.off_peak as Record<string, unknown>).input).toBe(0.66)
  })

  it('套餐渠道的确认页不显示价格输入，也不请求参考价', async () => {
    providers.value = [{ ...deepseekRow, name: 'kimi_code', id: 'kimi_code', billing: 'plan' as const }]
    installApi({ models: ['kimi-for-coding'] })
    const { host, app } = mountDialog({ provider: providers.value[0] })
    await flush()

    anyButton(host, '全选可用').click()
    await nextTick()
    footButton(host, '下一步').click()
    await flush()

    expect(host.querySelector('[data-testid="pull-plan-billing-note"]')).not.toBeNull()
    expect(host.querySelector('[data-testid^="draft-price-"]')).toBeNull()
    const lookupCalls = mockedRequest.mock.calls.filter(
      ([method, path]) => method === 'POST' && path === 'config/models/lookup-prices',
    )
    expect(lookupCalls).toHaveLength(0)

    app.unmount()
  })
})
