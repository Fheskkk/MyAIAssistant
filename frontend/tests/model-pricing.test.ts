import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import {
  library,
  modelPriceSummary,
  normalizeModelPrice,
  priceSummary,
  providers,
  type LibraryModel,
  type ModelProviderRow,
} from '../src/stores/modelAdmin'
import ModelEditorModal from '../src/views/settings/ModelEditorModal.vue'

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

const mockedRequest = vi.mocked(apiRequest)

function providerRow(overrides: Partial<ModelProviderRow> = {}): ModelProviderRow {
  return {
    name: 'deepseek',
    id: 'deepseek',
    display_name: 'DeepSeek API',
    base_url: 'https://api.deepseek.com',
    api_key_set: true,
    billing: 'api',
    health: { status: 'ok', errors: [] },
    ...overrides,
  }
}

function mountEditor(props: Record<string, unknown> = {}) {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ModelEditorModal, props)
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

function buttonByTestId(host: HTMLElement, testid: string): HTMLButtonElement {
  const found = host.querySelector<HTMLButtonElement>(`[data-testid="${testid}"]`)
  if (!found) throw new Error(`找不到按钮「${testid}」`)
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
  library.value = []
  providers.value = []
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('价格模型与摘要', () => {
  it('旧价格缺 currency/off_peak 时按人民币、无谷时价归一；摘要带币种', () => {
    const legacy = normalizeModelPrice({
      input: 2, output: 8, cache_write: null, cache_hit_5m: 0.5, cache_hit_1h: null,
    })
    expect(legacy).toEqual({
      currency: 'CNY', input: 2, output: 8, cache_write: null,
      cache_hit_5m: 0.5, cache_hit_1h: null, off_peak: null,
    })
    expect(priceSummary(legacy)).toContain('元/百万tok')
    expect(priceSummary(legacy)).not.toContain('含谷时价')

    const usd = normalizeModelPrice({
      currency: 'USD', input: 0.66, output: 1.98,
      off_peak: { input: 0.33, output: 0.99 },
    })
    expect(usd.currency).toBe('USD')
    expect(usd.off_peak?.input).toBe(0.33)
    expect(priceSummary(usd)).toContain('$/百万tok')
    expect(priceSummary(usd)).toContain('含谷时价')
    expect(modelPriceSummary(usd, 'plan')).toBe('套餐 · 不计费')
    expect(modelPriceSummary(usd, 'api')).toBe(priceSummary(usd))
  })
})

describe('模型编辑器的参考价、币种与谷时价', () => {
  it('填好模型名失焦后自动填入参考价（美元 + 谷时价），保存时一并写入', async () => {
    providers.value = [providerRow()]
    const saved: Record<string, unknown>[] = []
    mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      if (method === 'POST' && path === 'config/models/lookup-prices') {
        return {
          source: 'models.dev', available: true,
          prices: {
            'deepseek-v4-pro': {
              currency: 'USD',
              price: { input: 1.32, output: 3.96, cache_hit_5m: 0.044 },
              off_peak: { input: 0.66, output: 1.98, cache_hit_5m: 0.022 },
            },
          },
          missing: [],
        }
      }
      if (method === 'PUT' && path === 'config/models') {
        saved.push(body as Record<string, unknown>)
        return {}
      }
      if (method === 'GET' && path === 'config/models') return { models: [] }
      throw new Error(`unexpected ${method} ${path}`)
    })
    const { host, app } = mountEditor({ defaultProvider: 'deepseek' })
    await flush()

    const nameInput = input(host, 'model-editor-name')
    nameInput.value = 'deepseek-v4-pro'
    nameInput.dispatchEvent(new Event('input'))
    nameInput.dispatchEvent(new Event('blur'))
    await flush()

    expect(buttonByTestId(host, 'model-price-currency-USD').getAttribute('aria-pressed')).toBe('true')
    expect(input(host, 'model-price-input').value).toBe('1.32')
    expect(input(host, 'model-price-output').value).toBe('3.96')
    expect(buttonByTestId(host, 'model-offpeak-toggle').getAttribute('aria-pressed')).toBe('true')
    expect(input(host, 'model-offpeak-input').value).toBe('0.66')
    expect(host.querySelector('[data-testid="model-price-lookup-note"]')?.textContent)
      .toContain('填入参考价')

    footButton(host, '保存模型').click()
    await flush()

    expect(saved).toHaveLength(1)
    const price = saved[0].price as Record<string, unknown>
    expect(price.currency).toBe('USD')
    expect(price.input).toBe(1.32)
    expect((price.off_peak as Record<string, unknown>).input).toBe(0.66)

    app.unmount()
  })

  it('价格框逐字输入 0.02、谷时价逐字输入 0.01 时保持原文并正确保存', async () => {
    providers.value = [providerRow()]
    const saved: Record<string, unknown>[] = []
    mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      if (method === 'PUT' && path === 'config/models') {
        saved.push(body as Record<string, unknown>)
        return {}
      }
      if (method === 'GET' && path === 'config/models') return { models: [] }
      throw new Error(`unexpected ${method} ${path}`)
    })
    const { host, app } = mountEditor({ defaultProvider: 'deepseek' })
    await flush()

    const nameInput = input(host, 'model-editor-name')
    nameInput.value = 'deepseek-v4-pro'
    nameInput.dispatchEvent(new Event('input'))
    await nextTick()

    const priceInput = input(host, 'model-price-input')
    for (const ch of '0.02') {
      priceInput.value = priceInput.value + ch
      priceInput.dispatchEvent(new Event('input'))
      await nextTick()
    }
    expect(priceInput.value, '逐字输入 0.02 后输入框应完整显示 0.02').toBe('0.02')

    buttonByTestId(host, 'model-offpeak-toggle').click()
    await nextTick()
    const offPeakInput = input(host, 'model-offpeak-input')
    for (const ch of '0.01') {
      offPeakInput.value = offPeakInput.value + ch
      offPeakInput.dispatchEvent(new Event('input'))
      await nextTick()
    }
    expect(offPeakInput.value, '逐字输入 0.01 后输入框应完整显示 0.01').toBe('0.01')

    footButton(host, '保存模型').click()
    await flush()

    expect(saved).toHaveLength(1)
    const price = saved[0].price as Record<string, unknown>
    expect(price.input, '保存的标准价应为 0.02').toBe(0.02)
    expect((price.off_peak as Record<string, unknown>).input, '保存的谷时价应为 0.01').toBe(0.01)

    app.unmount()
  })

  it('切换币种只改单位不换算数字', async () => {
    providers.value = [providerRow()]
    const editing: LibraryModel = {
      ref: 'deepseek/deepseek-v4-pro',
      provider: 'deepseek',
      model: 'deepseek-v4-pro',
      category: '文本',
      input_modalities: ['文本'],
      output_modalities: ['文本'],
      price: {
        input: 2, output: 8, cache_write: null, cache_hit_5m: 0.5, cache_hit_1h: null,
      } as unknown as LibraryModel['price'],
    }
    const saved: Record<string, unknown>[] = []
    mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      if (method === 'PUT' && path === 'config/models') {
        saved.push(body as Record<string, unknown>)
        return {}
      }
      if (method === 'GET' && path === 'config/models') return { models: [] }
      throw new Error(`unexpected ${method} ${path}`)
    })
    const { host, app } = mountEditor({ model: editing, defaultProvider: 'deepseek' })
    await flush()

    expect(buttonByTestId(host, 'model-price-currency-CNY').getAttribute('aria-pressed')).toBe('true')
    buttonByTestId(host, 'model-price-currency-USD').click()
    await nextTick()

    expect(buttonByTestId(host, 'model-price-currency-USD').getAttribute('aria-pressed')).toBe('true')
    expect(input(host, 'model-price-input').value).toBe('2')

    footButton(host, '保存模型').click()
    await flush()

    const price = saved[0].price as Record<string, unknown>
    expect(price.currency).toBe('USD')
    expect(price.input).toBe(2)

    app.unmount()
  })

  it('套餐渠道不显示价格输入，也不请求参考价', async () => {
    providers.value = [providerRow({ name: 'kimi_code', id: 'kimi_code', billing: 'plan' })]
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'config/models') return { models: [] }
      throw new Error(`unexpected ${method} ${path}`)
    })
    const { host, app } = mountEditor({ defaultProvider: 'kimi_code' })
    await flush()

    expect(host.querySelector('[data-testid="model-plan-billing-note"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="model-price-input"]')).toBeNull()
    expect(host.querySelector('[data-testid="model-price-lookup"]')).toBeNull()

    app.unmount()
  })
})
