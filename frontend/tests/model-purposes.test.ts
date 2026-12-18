import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import {
  library,
  roles,
  rolesError,
  rolesLoading,
  type LibraryModel,
} from '../src/stores/modelAdmin'
import ModelPurposesPanel from '../src/views/settings/ModelPurposesPanel.vue'

vi.mock('../src/views/settings/SpeechServiceCard.vue', () => ({
  default: { template: '<div data-testid="speech-card-stub"></div>' },
}))
vi.mock('../src/views/settings/EmbeddingSpacesCard.vue', () => ({
  default: { template: '<div data-testid="embedding-card-stub"></div>' },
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

function mountPanel(): { host: HTMLElement; app: ReturnType<typeof createApp> } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ModelPurposesPanel)
  app.mount(host)
  return { host, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

beforeEach(() => {
  mockedRequest.mockReset()
  mockedRequest.mockResolvedValue({})
  library.value = [textModel('custom/listed-model')]
  roles.value = { chat: 'custom/legacy-model' }
  rolesError.value = ''
  rolesLoading.value = false
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('ModelPurposesPanel', () => {
  it('用途候选只来自模型库，历史库外绑定不会作为候选或手动输入保留', async () => {
    const { host, app } = mountPanel()
    await flush()

    const chat = host.querySelector('[data-role="chat"]') as HTMLElement
    expect(chat.textContent).toContain('不在模型库')
    expect(chat.textContent).toContain('请先到模型库添加该模型后重新选择')
    expect(chat.querySelector('input[aria-label="chat 手动绑定"]')).toBeNull()
    expect(chat.textContent).not.toContain('手动')

    const trigger = chat.querySelector('[data-testid="role-select-chat"]') as HTMLButtonElement
    trigger.click()
    await flush()

    const options = [...host.querySelectorAll('[role="option"]')]
    expect(options.some((option) => option.textContent?.includes('listed-model'))).toBe(true)
    expect(options.some((option) => option.textContent?.includes('legacy-model'))).toBe(false)
    expect(host.querySelector('input[aria-label="chat 手动绑定"]')).toBeNull()
    expect(host.querySelector('[data-testid="role-add-to-library"]')).not.toBeNull()
    expect(host.textContent).not.toContain('手动输入 provider/model')

    app.unmount()
  })

  it('模型库为空时引导先添加模型，不提供绕过模型库的输入框', async () => {
    library.value = []
    roles.value = {}
    const { host, app } = mountPanel()
    await flush()

    expect(host.textContent).toContain('模型库为空')
    expect(host.textContent).toContain('请先添加模型')
    expect(host.querySelector('input[aria-label$="手动绑定"]')).toBeNull()
    expect(host.textContent).not.toContain('手动输入 provider/model')

    app.unmount()
  })

  it('绑定模型处于渠道冷却时展示可见错误提示', async () => {
    const model = textModel('custom/limited-model')
    model.health = {
      status: 'paused',
      error_code: 'insufficient_quota',
      message: 'Free quota exhausted',
      next_probe_at: '2026-12-08T11:30:00+08:00',
    }
    library.value = [model]
    roles.value = { chat: 'custom/limited-model' }
    const { host, app } = mountPanel()
    await flush()

    const alert = host.querySelector('[data-testid="purpose-health-alert"]')
    expect(alert).not.toBeNull()
    expect(alert?.textContent).toContain('该模型当前不可用')
    expect(alert?.textContent).toContain('额度不足')
    expect(alert?.textContent).toContain('恢复探测')

    app.unmount()
  })

  it('选择库内模型后通过持久化角色接口保存', async () => {
    const { host, app } = mountPanel()
    await flush()

    const trigger = host.querySelector('[data-testid="role-select-chat"]') as HTMLButtonElement
    trigger.click()
    await flush()
    const option = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')]
      .find((item) => item.textContent?.includes('listed-model'))
    option?.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith(
      'PUT',
      'config/roles/chat',
      { model: 'custom/listed-model' },
    )
    app.unmount()
  })
})
