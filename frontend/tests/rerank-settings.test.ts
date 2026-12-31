import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import {
  library,
  roleAvailability,
  roles,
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

function model(ref: string, category: string): LibraryModel {
  const slash = ref.indexOf('/')
  return {
    ref,
    provider: ref.slice(0, slash),
    model: ref.slice(slash + 1),
    category,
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
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
}

function baseStatus(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    enabled: true,
    model: 'jina/reranker-v2',
    state: 'enabled',
    protocol: 'jina',
    reason: null,
    error: null,
    retry_at: null,
    cooldown_seconds: 0,
    available: true,
    ...overrides,
  }
}

let rerankPayload: unknown
let togglePayload: unknown

beforeEach(() => {
  rerankPayload = baseStatus()
  togglePayload = baseStatus({ enabled: false, state: 'off', reason: null })
  mockedRequest.mockReset()
  mockedRequest.mockImplementation(async (method: string, path: string) => {
    if (method === 'GET' && path === 'config/rerank') {
      if (rerankPayload instanceof Error) throw rerankPayload
      return rerankPayload
    }
    if (method === 'PUT' && path === 'config/rerank') return togglePayload
    // 配置托管角色：写面一律 400（面板不该再发这个请求；发了也按拒绝处理）
    if (method === 'PUT' && path === 'config/roles/rerank') {
      throw Object.assign(new Error('请求失败（HTTP 400）'), {
        status: 400, body: { error: 'embedding_binding_retired' },
      })
    }
    return {}
  })
  library.value = [
    model('custom/chat-model', '文本'),
    model('custom/vector-model', '向量'),
    model('jina/reranker-v2', '重排'),
  ]
  roles.value = { chat: 'custom/chat-model', rerank: 'jina/reranker-v2' }
  roleAvailability.value = {}
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('重排用途与状态卡', () => {
  it('重排 / 向量不在用途下拉里（配置托管）：状态卡展示来自配置文件的模型，并说明去配置文件改绑', async () => {
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="role-select-rerank"]')).toBeNull()
    expect(host.querySelector('[data-testid="role-select-embedding"]')).toBeNull()
    expect(host.querySelector('[data-testid="role-select-chat"]')).not.toBeNull()
    expect(host.textContent).toContain('向量与重排')
    expect(host.textContent).toContain('roles.embedding / roles.rerank')

    const model = host.querySelector('[data-testid="rerank-model"]')?.textContent ?? ''
    expect(model).toContain('reranker-v2')
    expect(host.querySelector('[data-testid="rerank-status-card"]')?.textContent)
      .toContain('重排模型在配置文件里维护')
    // 没有「重新选择」按钮，也不会向 PUT /config/roles/rerank 发请求
    expect(host.querySelector('[data-testid="rerank-rechoose"]')).toBeNull()
    expect(mockedRequest.mock.calls.some(
      (call) => call[0] === 'PUT' && String(call[1]).startsWith('config/roles/'),
    )).toBe(false)

    // 提示条深链接落点：两处 data-role 锚点存在
    expect(host.querySelector('[data-role="rerank"]')).not.toBeNull()
    expect(host.querySelector('[data-role="embedding"]')).not.toBeNull()

    app.unmount()
  })

  it('旧配置把重排绑到聊天模型时只说明不生效原因，不提供改选', async () => {
    roles.value = { chat: 'custom/chat-model', rerank: 'custom/chat-model' }
    rerankPayload = baseStatus({
      enabled: true,
      state: 'unconfigured',
      reason: 'wrong_category',
    })
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="rerank-wrong-category"]')).toBeNull()
    expect(host.querySelector('[data-testid="rerank-rechoose"]')).toBeNull()
    expect(host.querySelector('[data-testid="rerank-state-desc"]')?.textContent)
      .toContain('绑定的模型不是「重排」类型')
    expect(mockedRequest.mock.calls.some(
      (call) => call[0] === 'PUT' && String(call[1]).startsWith('config/roles/'),
    )).toBe(false)

    app.unmount()
  })

  it('渠道里没有重排类模型时不再给下拉空态，状态卡按「未配置」解释', async () => {
    library.value = [model('custom/chat-model', '文本')]
    roles.value = { chat: 'custom/chat-model' }
    rerankPayload = baseStatus({ enabled: true, model: '', state: 'unconfigured', reason: 'unbound' })
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="rerank-no-models"]')).toBeNull()
    expect(host.querySelector('[data-testid="rerank-state-desc"]')?.textContent)
      .toContain('还没有绑定重排模型')
    expect(host.querySelector('[data-testid="rerank-model"]')?.textContent).toContain('未绑定')

    app.unmount()
  })

  it.each([
    ['enabled', baseStatus(), '正常'],
    ['cooldown', baseStatus({
      enabled: true,
      state: 'cooldown',
      reason: 'protocol_unconfigured',
      retry_at: '2026-12-19T12:30:00+08:00',
      cooldown_seconds: 90,
    }), '冷却中'],
    ['failed_last', baseStatus({
      state: 'failed_last',
      error: { code: 'upstream_timeout', message: '上游超时', at: '2026-12-19T11:00:00+08:00' },
    }), '上次失败'],
    ['unconfigured', baseStatus({
      enabled: true,
      model: '',
      state: 'unconfigured',
      reason: 'unbound',
    }), '未配置'],
    ['off', baseStatus({ enabled: false, state: 'off' }), '已关闭'],
  ])('状态 %s 展示对应中文标签与说明', async (_key, payload, label) => {
    rerankPayload = payload
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="rerank-state-label"]')?.textContent?.trim()).toBe(label)
    expect(host.querySelector('[data-testid="rerank-model"]')?.textContent?.trim())
      .toBe('jina · reranker-v2')
    expect(host.querySelector('[data-testid="rerank-protocol"]')).toBeNull()
    expect(host.querySelector('[data-testid="rerank-state-desc"]')?.textContent).toBeTruthy()

    app.unmount()
  })

  it('冷却或失败时显示原因、错误明细与恢复时间', async () => {
    rerankPayload = baseStatus({
      state: 'cooldown',
      reason: 'client_invalid',
      retry_at: '2026-12-19T12:30:00+08:00',
      cooldown_seconds: 90,
      error: { code: 'rate_limited', message: '触发上游限流', at: '2026-12-19T11:00:00+08:00' },
    })
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="rerank-state-desc"]')?.textContent)
      .toContain('重排服务配置无效')
    expect(host.querySelector('[data-testid="rerank-retry"]')?.textContent).toContain('恢复')
    expect(host.querySelector('[data-testid="rerank-error"]')?.textContent)
      .toContain('触发上游限流')
    expect(host.querySelector('[data-testid="rerank-error"]')?.textContent)
      .not.toContain('rate_limited')

    app.unmount()
  })

  it.each([
    ['unbound', '还没有绑定重排模型'],
    ['protocol_unconfigured', '重排服务还没配置好'],
    ['wrong_category', '绑定的模型不是「重排」类型'],
    ['model_disabled', '绑定的渠道或模型已停用'],
    ['client_invalid', '重排服务配置无效'],
  ])('未配置原因 %s 给出对应中文说明', async (reason, expected) => {
    rerankPayload = baseStatus({ model: '', state: 'unconfigured', reason })
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="rerank-state-desc"]')?.textContent).toContain(expected)

    app.unmount()
  })

  it('关闭状态说明检索按普通排序且不报错', async () => {
    rerankPayload = baseStatus({ enabled: false, state: 'off', model: '' })
    const { host, app } = mountPanel()
    await flush()

    const desc = host.querySelector('[data-testid="rerank-state-desc"]')?.textContent ?? ''
    expect(desc).toContain('检索按普通排序，不会报错')
    expect(desc).toContain('重排已关闭')

    app.unmount()
  })

  it('开关调用 PUT /config/rerank 并回显新状态', async () => {
    const { host, app } = mountPanel()
    await flush()

    const toggle = host.querySelector('[data-testid="rerank-enabled-toggle"]') as HTMLInputElement
    expect(toggle.checked).toBe(true)
    toggle.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('PUT', 'config/rerank', { enabled: false })
    expect(host.querySelector('[data-testid="rerank-state-label"]')?.textContent?.trim()).toBe('已关闭')

    app.unmount()
  })

  it('开关失败时保留原状态并显示后端原因', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'config/rerank') return baseStatus()
      if (method === 'PUT' && path === 'config/rerank') {
        throw new Error('请求失败（HTTP 400）：invalid_rerank')
      }
      return {}
    })
    const { host, app } = mountPanel()
    await flush()

    const toggle = host.querySelector('[data-testid="rerank-enabled-toggle"]') as HTMLInputElement
    toggle.click()
    await flush()

    expect(host.querySelector('[data-testid="rerank-action-error"]')?.textContent)
      .toContain('invalid_rerank')
    expect(host.querySelector('[data-testid="rerank-state-label"]')?.textContent?.trim()).toBe('正常')

    app.unmount()
  })

  it('状态接口失败时可用 roles.availability 后备展示，并给出刷新失败说明', async () => {
    rerankPayload = new Error('请求失败（HTTP 503）：rerank_unavailable')
    roleAvailability.value = {
      rerank: {
        state: 'cooldown',
        model: 'jina/reranker-v2',
        protocol: 'jina',
        reason: 'client_invalid',
        retry_at: '2026-12-19T12:30:00+08:00',
      },
    }
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="rerank-state-label"]')?.textContent?.trim()).toBe('冷却中')
    expect(host.querySelector('[data-testid="rerank-state-desc"]')?.textContent)
      .toContain('重排服务配置无效')
    expect(host.textContent).toContain('状态刷新失败')

    app.unmount()
  })

  it('状态接口失败且无后备时显示可重试的错误横幅', async () => {
    rerankPayload = new Error('请求失败（HTTP 503）：rerank_unavailable')
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="rerank-load-error"]')?.textContent)
      .toContain('rerank_unavailable')
    const retry = host.querySelector('[data-testid="rerank-load-error"] button') as HTMLButtonElement
    retry.click()
    await flush()
    const calls = mockedRequest.mock.calls.filter(
      (call) => call[0] === 'GET' && call[1] === 'config/rerank',
    )
    expect(calls.length).toBeGreaterThanOrEqual(2)

    app.unmount()
  })

  it('服务不可用时在卡上标注，不影响普通检索说明', async () => {
    rerankPayload = baseStatus({ available: false })
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="rerank-status-card"]')?.textContent)
      .toContain('服务不可用')

    app.unmount()
  })
})
