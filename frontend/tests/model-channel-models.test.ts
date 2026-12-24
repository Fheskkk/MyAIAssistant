import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import { library, providers, roles, type LibraryModel } from '../src/stores/modelAdmin'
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

function textModel(ref: string): LibraryModel {
  const slash = ref.indexOf('/')
  return {
    ref,
    provider: ref.slice(0, slash),
    model: ref.slice(slash + 1),
    category: '文本',
    input_modalities: ['文本'],
    output_modalities: ['文本'],
    price: { input: null, output: null, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
  }
}

function mountPanel(): { host: HTMLElement; app: ReturnType<typeof createApp>; emitted: string[] } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const emitted: string[] = []
  const app = createApp(ModelChannelsPanel, {
    onOpenPurposes: () => emitted.push('open-purposes'),
  })
  app.mount(host)
  return { host, app, emitted }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

beforeEach(() => {
  mockedRequest.mockReset()
  mockedRequest.mockResolvedValue({})
  roles.value = { chat: 'dashscope/qwen-max' }
  library.value = [textModel('dashscope/qwen-max'), textModel('dashscope/qwen-free')]
  providers.value = [{
    name: 'dashscope',
    base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    api_key_set: true,
    health: { status: 'ok', errors: [] },
  }]
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('渠道详情里的模型（A10b）', () => {
  it('展开渠道即列出模型名与用途标签，不再需要独立模型库页', async () => {
    const { host, app } = mountPanel()
    await flush()

    const toggle = host.querySelector('[data-testid="channel-models-toggle-dashscope"]') as HTMLButtonElement
    toggle.click()
    await flush()

    const detail = host.querySelector('[data-testid="channel-models-dashscope"]') as HTMLElement
    expect(detail).not.toBeNull()
    expect(detail.textContent).toContain('qwen-max')
    expect(detail.textContent).toContain('qwen-free')
    expect(detail.textContent).toContain('主对话')
    expect(detail.textContent).toContain('未被用途使用')
    expect(host.textContent).not.toContain('模型库')

    app.unmount()
  })

  it('灵魂复核绑定在模型用途标签里显示中文名', async () => {
    roles.value = { chat: 'dashscope/qwen-max', soul_review: 'dashscope/qwen-max' }
    const { host, app } = mountPanel()
    await flush()

    ;(host.querySelector('[data-testid="channel-models-toggle-dashscope"]') as HTMLButtonElement).click()
    await flush()

    const detail = host.querySelector('[data-testid="channel-models-dashscope"]') as HTMLElement
    expect(detail.textContent).toContain('灵魂复核')
    expect(detail.textContent).not.toContain('soul_review')

    app.unmount()
  })

  it('被用途绑定的模型不能直接删除：提示先改绑并跳到用途配置', async () => {
    const { host, app, emitted } = mountPanel()
    await flush()

    ;(host.querySelector('[data-testid="channel-models-toggle-dashscope"]') as HTMLButtonElement).click()
    await flush()

    const bound = host.querySelector('[data-model-ref="dashscope/qwen-max"]') as HTMLElement
    ;(bound.querySelector('button[title="删除模型"]') as HTMLButtonElement).click()
    await flush()

    const warning = host.querySelector('[data-testid="model-delete-bound"]')
    expect(warning).not.toBeNull()
    expect(warning?.textContent).toContain('先到「用途配置」改成别的模型')
    expect(host.textContent).toContain('主对话')
    expect(mockedRequest).not.toHaveBeenCalledWith('DELETE', expect.stringContaining('config/models'))

    ;(host.querySelector('[data-testid="model-delete-rebind"]') as HTMLButtonElement).click()
    await flush()
    expect(emitted).toEqual(['open-purposes'])

    app.unmount()
  })

  it('未被使用的模型可以直接删除', async () => {
    const { host, app } = mountPanel()
    await flush()

    ;(host.querySelector('[data-testid="channel-models-toggle-dashscope"]') as HTMLButtonElement).click()
    await flush()

    const free = host.querySelector('[data-model-ref="dashscope/qwen-free"]') as HTMLElement
    ;(free.querySelector('button[title="删除模型"]') as HTMLButtonElement).click()
    await flush()

    expect(host.querySelector('[data-testid="model-delete-bound"]')).toBeNull()
    const confirm = [...host.querySelectorAll<HTMLButtonElement>('.mm-modal-foot button')]
      .find((item) => item.textContent?.includes('确认删除'))
    confirm?.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith(
      'DELETE',
      'config/models?ref=dashscope%2Fqwen-free',
    )

    app.unmount()
  })
})
