import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import { providersLoading, registryVendors } from '../src/stores/modelAdmin'
import ChannelPullDialog from '../src/views/settings/ChannelPullDialog.vue'

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

const mockedRequest = vi.mocked(apiRequest)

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

function formInputs(host: HTMLElement): HTMLInputElement[] {
  return [...host.querySelectorAll<HTMLInputElement>('.mm-field input')]
}

function fill(input: HTMLInputElement, value: string): void {
  input.value = value
  input.dispatchEvent(new Event('input'))
}

function vendorButtons(host: HTMLElement): HTMLButtonElement[] {
  return [...host.querySelectorAll<HTMLButtonElement>('.mm-vendor-row button')]
}

function footButton(host: HTMLElement, text: string): HTMLButtonElement {
  const found = [...host.querySelectorAll<HTMLButtonElement>('.mm-modal-foot button')]
    .find((button) => button.textContent?.includes(text))
  if (!found) throw new Error(`找不到按钮「${text}」`)
  return found
}

beforeEach(() => {
  mockedRequest.mockReset()
  providersLoading.value = false
  registryVendors.value = []
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('添加渠道向导的常用服务商', () => {
  it('常用服务商来自后端注册表，只列带 Base URL 的厂商，点一下就填好渠道名和地址', async () => {
    registryVendors.value = [
      { id: 'openai', display: 'OpenAI', base_url_shape: 'https://api.openai.com/v1' },
      { id: 'generic', display: '通用型号形态', base_url_shape: null },
    ]
    const { host, app } = mountDialog()
    await flush()

    const buttons = vendorButtons(host)
    expect(buttons.map((button) => button.textContent?.trim()), '预设按钮应只来自注册表里带 Base URL 的厂商').toEqual(['OpenAI'])
    expect(host.querySelector('[data-testid="vendor-presets-empty"]')).toBeNull()

    buttons[0].click()
    await nextTick()
    const [name, baseUrl] = formInputs(host)
    expect(name.value).toBe('openai')
    expect(baseUrl.value).toBe('https://api.openai.com/v1')

    app.unmount()
  })

  it('注册表给不出厂商时显示说明，不凭空冒出预设，仍可手填新建渠道', async () => {
    registryVendors.value = []
    const onSaved = vi.fn()
    const { host, app } = mountDialog({ onSaved })
    await flush()

    expect(vendorButtons(host), '注册表为空时不应出现任何内置预设按钮').toHaveLength(0)
    const hint = host.querySelector('[data-testid="vendor-presets-empty"]')
    expect(hint, '注册表为空时应显示厂商清单取不到的说明').not.toBeNull()
    expect(hint?.textContent).toContain('厂商清单暂时取不到')

    const [name, baseUrl, apiKey] = formInputs(host)
    fill(name, 'siliconflow')
    fill(baseUrl, 'https://api.siliconflow.cn/v1')
    fill(apiKey, 'sk-test')
    footButton(host, '仅保存渠道').click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'config/providers', {
      name: 'siliconflow',
      base_url: 'https://api.siliconflow.cn/v1',
      api_key: 'sk-test',
    })
    expect(onSaved, '手填保存成功后应通知上层刷新').toHaveBeenCalledTimes(1)

    app.unmount()
  })

  it('厂商清单还在加载时不提示取不到，加载完仍为空才提示', async () => {
    registryVendors.value = []
    providersLoading.value = true
    const { host, app } = mountDialog()
    await flush()

    expect(host.querySelector('[data-testid="vendor-presets-empty"]'), '加载中不应误报取不到').toBeNull()

    providersLoading.value = false
    await nextTick()
    expect(host.querySelector('[data-testid="vendor-presets-empty"]'), '加载结束仍为空应显示说明').not.toBeNull()

    app.unmount()
  })
})
