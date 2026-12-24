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
vi.mock('../src/views/settings/ImageServiceCard.vue', () => ({
  default: { template: '<div data-testid="image-card-stub"></div>' },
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
    expect(chat.textContent).toContain('不在渠道模型列表')
    expect(chat.textContent).toContain('请先到渠道管理添加该模型后重新选择')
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

  it('灵魂复核在用途配置里可见、可选并保存到持久化角色接口', async () => {
    roles.value = {}
    const { host, app } = mountPanel()
    await flush()

    const card = host.querySelector('[data-role="soul_review"]') as HTMLElement
    expect(card).not.toBeNull()
    expect(card.textContent).toContain('灵魂复核')
    const trigger = card.querySelector('[data-testid="role-select-soul_review"]') as HTMLButtonElement
    trigger.click()
    await flush()
    const option = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')]
      .find((item) => item.textContent?.includes('listed-model'))
    option?.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith(
      'PUT',
      'config/roles/soul_review',
      { model: 'custom/listed-model' },
    )
    app.unmount()
  })

  it('模型库为空时引导先添加模型，不提供绕过模型库的输入框', async () => {
    library.value = []
    roles.value = {}
    const { host, app } = mountPanel()
    await flush()

    expect(host.textContent).toContain('还没有可绑定的模型')
    expect(host.textContent).toContain('请先到渠道管理')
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

  it('保存被拒时以错误体里的 detail 作为提示（新错误契约）', async () => {
    const { host, app } = mountPanel()
    await flush()

    mockedRequest.mockRejectedValueOnce(Object.assign(
      new Error('请求失败（HTTP 409）：roles_revision_conflict'),
      { body: { error: 'roles_revision_conflict', detail: '用途绑定已被别处改动，请刷新后重试' } },
    ))

    const trigger = host.querySelector('[data-testid="role-select-chat"]') as HTMLButtonElement
    trigger.click()
    await flush()
    const option = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')]
      .find((item) => item.textContent?.includes('listed-model'))
    option?.click()
    await flush()

    const alert = host.querySelector('[data-testid="role-save-error"]') as HTMLElement
    expect(alert.textContent).toBe('用途绑定已被别处改动，请刷新后重试')
    app.unmount()
  })

  it('两级下拉：左列渠道带计数，换渠道只重算右列，搜索显示命中数', async () => {
    library.value = [
      textModel('alpha/model-a'),
      textModel('alpha/model-b'),
      textModel('beta/model-c'),
    ]
    roles.value = { chat: 'beta/model-c' }
    const { host, app } = mountPanel()
    await flush()

    const trigger = host.querySelector('[data-testid="role-select-chat"]') as HTMLButtonElement
    trigger.click()
    await flush()

    const channels = [...host.querySelectorAll<HTMLButtonElement>('.dd-channel')]
    expect(channels.map((item) => item.textContent?.replace(/\s+/g, ''))).toEqual(['alpha2', 'beta1'])
    expect(channels[1].classList.contains('cur'), '打开时定位到当前绑定所在渠道').toBe(true)

    const models = (): string => host.querySelector('.dd-col--models')?.textContent ?? ''
    expect(models()).toContain('model-c')
    expect(models()).not.toContain('model-a')

    channels[0].click()
    await flush()
    expect(models()).toContain('model-a')
    expect(models()).toContain('model-b')
    expect(models()).not.toContain('model-c')

    const search = host.querySelector('[data-testid="role-search-chat"]') as HTMLInputElement
    search.value = 'model-b'
    search.dispatchEvent(new Event('input'))
    await flush()
    expect(host.querySelector('.dd-search .cnt')?.textContent).toBe('1 / 3')
    expect(models()).toContain('model-b')
    expect(models()).not.toContain('model-a')

    app.unmount()
  })
})
