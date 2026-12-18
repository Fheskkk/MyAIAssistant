import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import ModelSelector from '../src/components/ModelSelector.vue'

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

const mockedRequest = vi.mocked(apiRequest)

const MODEL_ROWS = [
  {
    ref: 'alpha/chat-model', provider: 'alpha', model: 'chat-model', category: '文本',
    input_modalities: ['文本'], output_modalities: ['文本'],
    price: { input: 1, output: 2, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
  },
  {
    ref: 'alpha/chat-model-2', provider: 'alpha', model: 'chat-model-2', category: '文本',
    input_modalities: ['文本'], output_modalities: ['文本'],
    price: { input: 1, output: 2, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
  },
  {
    ref: 'alpha/embed-model', provider: 'alpha', model: 'embed-model', category: '向量',
    input_modalities: ['文本'], output_modalities: ['向量'],
    price: { input: 1, output: null, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
  },
  {
    ref: 'beta/beta-chat', provider: 'beta', model: 'beta-chat', category: '视觉',
    input_modalities: ['文本', '图片'], output_modalities: ['文本'],
    price: { input: 1, output: 2, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
  },
]

function installApi(overrides: { put?: () => Promise<unknown> } = {}): void {
  mockedRequest.mockImplementation(async (method: string, path: string) => {
    if (method === 'PUT' && path.startsWith('config/roles/')) {
      if (overrides.put) return overrides.put()
      return {}
    }
    if (path === 'config/models') return { models: MODEL_ROWS }
    if (path === 'config/roles') return { roles: { chat: 'alpha/chat-model' } }
    if (path === 'config/providers') {
      return {
        providers: [
          {
            name: 'alpha', base_url: 'https://alpha.test/v1', api_key_set: true,
            health: { status: 'ok', errors: [] },
          },
          {
            name: 'beta', base_url: 'https://beta.test/v1', api_key_set: false,
            health: { status: 'error', errors: [] },
          },
        ],
      }
    }
    throw new Error(`unexpected ${method} ${path}`)
  })
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

function mount(): { host: HTMLElement; app: ReturnType<typeof createApp> } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ModelSelector)
  app.mount(host)
  return { host, app }
}

async function openPanel(host: HTMLElement): Promise<void> {
  await flush()
  ;(host.querySelector('.ms-btn') as HTMLButtonElement).click()
  await flush()
}

beforeEach(() => {
  mockedRequest.mockReset()
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('顶栏模型切换（A10b）', () => {
  it('模型状态读取失败时显示「状态不可用」，不伪装成未选择', async () => {
    mockedRequest.mockRejectedValue(new Error('连接失败'))
    const { host, app } = mount()
    await flush()

    const button = host.querySelector('.ms-btn') as HTMLButtonElement
    expect(button.textContent).toContain('状态不可用')
    expect(button.getAttribute('title')).toContain('模型状态不可用')

    app.unmount()
  })

  it('按渠道分组、只列对话类模型，不可用渠道整组置灰', async () => {
    installApi()
    const { host, app } = mount()
    await openPanel(host)

    const labels = [...host.querySelectorAll('.ms-group-label')].map((item) => item.textContent?.replace(/\s+/g, ''))
    expect(labels).toEqual(['alpha', 'beta密钥未设·不可用'])

    expect(host.textContent).toContain('chat-model')
    expect(host.textContent).toContain('beta-chat')
    expect(host.textContent, '向量模型不进入对话切换').not.toContain('embed-model')

    const betaItem = [...host.querySelectorAll<HTMLButtonElement>('.ms-item')]
      .find((item) => item.textContent?.includes('beta-chat'))
    expect(betaItem?.disabled, '停用渠道整组不可点').toBe(true)
    expect(betaItem?.classList.contains('is-off')).toBe(true)

    app.unmount()
  })

  it('选中可用模型走 roles.chat 持久化，失败给中文提示', async () => {
    installApi()
    const { host, app } = mount()
    await openPanel(host)

    const item = [...host.querySelectorAll<HTMLButtonElement>('.ms-item')]
      .find((entry) => entry.textContent?.includes('chat-model-2'))
    item?.click()
    await flush()
    expect(mockedRequest).toHaveBeenCalledWith('PUT', 'config/roles/chat', { model: 'alpha/chat-model-2' })

    app.unmount()
  })

  it('保存失败时显示中文错误，不静默改坏当前绑定', async () => {
    installApi({ put: () => Promise.reject(new Error('403 无权限')) })
    const { host, app } = mount()
    await openPanel(host)

    const item = [...host.querySelectorAll<HTMLButtonElement>('.ms-item')]
      .find((entry) => entry.textContent?.includes('chat-model-2'))
    item?.click()
    await flush()

    const error = host.querySelector('.ms-error')
    expect(error?.textContent).toContain('模型没有切换成功')
    expect(error?.textContent).toContain('403 无权限')

    app.unmount()
  })
})
