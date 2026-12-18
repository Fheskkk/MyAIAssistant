import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import { library, type LibraryModel } from '../src/stores/modelAdmin'
import EmbeddingSpacesCard from '../src/views/settings/EmbeddingSpacesCard.vue'

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

const mockedRequest = vi.mocked(apiRequest)

function mountCard(): { host: HTMLElement; vm: any } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const vm = createApp(EmbeddingSpacesCard).mount(host)
  return { host, vm }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

const spacesPayload = {
  active_space_id: 'vsp_a',
  spaces: [
    {
      space_id: 'vsp_a',
      provider: 'fake',
      model: 'fake-8',
      dimensions: 8,
      metric: 'cosine',
      status: 'active',
      chunks: 3,
      job: { job_id: 'job_a', status: 'ready', processed: 3, total: 3, error: null },
    },
    {
      space_id: 'vsp_b',
      provider: 'fake',
      model: 'fake-16',
      dimensions: 16,
      status: 'building',
      chunks: 1,
      job: { job_id: 'job_b', status: 'running', processed: 1, total: 4, error: null },
    },
    {
      space_id: 'vsp_c',
      provider: 'fake',
      model: 'fake-bad',
      dimensions: 8,
      status: 'failed',
      chunks: 0,
      job: { job_id: 'job_c', status: 'failed', processed: 0, total: 4, error: 'RuntimeError' },
    },
    {
      space_id: 'vsp_d',
      provider: 'fake',
      model: 'fake-24',
      dimensions: 24,
      status: 'ready',
      chunks: 4,
      job: null,
    },
  ],
  rerank: { enabled: true },
  remote_egress: {
    enabled: true,
    notice: '构建或切换时，知识片段正文会发送到远程 embedding 服务商。',
  },
}

function vectorModel(provider: string, model: string): LibraryModel {
  return {
    ref: `${provider}/${model}`,
    provider,
    model,
    category: '向量',
    input_modalities: ['文本'],
    output_modalities: ['向量'],
    price: { input: null, output: null, cache_write: null, cache_hit_5m: null, cache_hit_1h: null },
  }
}

beforeEach(() => {
  mockedRequest.mockReset()
  vi.stubGlobal('fetch', vi.fn())
  library.value = [
    vectorModel('fake', 'fake-8'),
    vectorModel('fake', 'fake-16'),
    vectorModel('fake', 'fake-128'),
  ]
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
})

function mockBackend(overrides?: { spacesStatus?: number; payload?: unknown }): void {
  mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
    if (method === 'GET' && path === 'knowledge/embeddings/spaces') {
      if (overrides?.spacesStatus === 503) {
        throw Object.assign(new Error('请求失败（HTTP 503）'), { status: 503 })
      }
      return overrides?.payload ?? spacesPayload
    }
    if (method === 'GET' && path === 'config/rerank') {
      return { enabled: true }
    }
    if (method === 'POST' && path === 'knowledge/embeddings/spaces') {
      return {
        job_id: 'job_new',
        space_id: 'vsp_new',
        status: 'ready',
        processed: 4,
        total: 4,
        error: null,
        requested: body,
      }
    }
    if (method === 'POST' && path === 'knowledge/embeddings/spaces/vsp_d/switch') {
      return { active_space_id: 'vsp_d', space: spacesPayload.spaces[3], embedded: 0 }
    }
    if (method === 'POST' && path === 'knowledge/embeddings/jobs/job_c/retry') {
      return { job_id: 'job_c', space_id: 'vsp_c', status: 'queued', processed: 0, total: 4, error: null }
    }
    if (method === 'PUT' && path === 'config/rerank') {
      return { enabled: (body as { enabled?: boolean } | undefined)?.enabled ?? false }
    }
    return {}
  })
}

describe('EmbeddingSpacesCard', () => {
  it('展示当前激活模型、空间状态、进度、错误与远程外发提示', async () => {
    mockBackend()
    const { host } = mountCard()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'knowledge/embeddings/spaces')
    expect(mockedRequest).toHaveBeenCalledWith('GET', 'config/rerank')
    const text = host.textContent ?? ''
    expect(text).toContain('当前激活')
    expect(text).toContain('fake-8')
    expect(text).toContain('构建中')
    expect(text).toContain('25%')
    expect(text).toContain('RuntimeError')
    expect(text).toContain('远程 embedding 服务商')
  })

  it('当前空间不重复展示模型维度，已完成作业不显示历史进度', async () => {
    const active = spacesPayload.spaces[0]
    mockBackend({
      payload: {
        ...spacesPayload,
        spaces: [{
          ...active,
          chunks: 1,
          job: { ...active.job, processed: 0, total: 0 },
        }],
      },
    })
    const { host } = mountCard()
    await flush()

    const activeLine = host.querySelector('[data-testid="embedding-active-model"]')
    const row = host.querySelector('[data-testid="embedding-space-row"]')
    expect(activeLine?.textContent).toContain('fake-8')
    expect(activeLine?.textContent).toContain('8 维')
    expect(row?.textContent).not.toContain('fake-8')
    expect(row?.textContent).not.toContain('8 维')
    expect(row?.textContent).toContain('1 个片段向量')
    expect(row?.textContent).toContain('当前使用')
    expect(row?.textContent).not.toContain('0/0')
    expect(row?.textContent).not.toContain('0%')
  })

  it('构建新空间、切换就绪空间与重试失败作业', async () => {
    mockBackend()
    const { host } = mountCard()
    await flush()

    const providerSelect = host.querySelector(
      '[data-testid="embedding-provider-select"]',
    ) as HTMLSelectElement
    expect(providerSelect.value).toBe('fake')
    const modelSelect = host.querySelector(
      '[data-testid="embedding-model-select"]',
    ) as HTMLSelectElement
    // 模型候选只展示模型名（不带渠道前缀）
    const labels = [...modelSelect.options].map((option) => option.textContent)
    expect(labels).toContain('fake-128')
    expect(labels.some((label) => label?.includes('/'))).toBe(false)

    modelSelect.value = 'fake-128'
    modelSelect.dispatchEvent(new Event('change'))

    const buildButton = host.querySelector(
      '[data-testid="embedding-build"]',
    ) as HTMLButtonElement
    buildButton.click()
    await flush()

    const buildCall = mockedRequest.mock.calls.find(
      (call) => call[0] === 'POST' && call[1] === 'knowledge/embeddings/spaces',
    )
    expect(buildCall?.[2]).toEqual(expect.objectContaining({
      provider: 'fake',
      model: 'fake-128',
    }))
    expect(buildCall?.[2]).not.toHaveProperty('dimensions')

    const switchButton = host.querySelector(
      '[data-testid="embedding-switch"]',
    ) as HTMLButtonElement
    switchButton.click()
    await flush()
    expect(mockedRequest).toHaveBeenCalledWith(
      'POST',
      'knowledge/embeddings/spaces/vsp_d/switch',
    )

    const retryButton = host.querySelector(
      '[data-testid="embedding-retry"]',
    ) as HTMLButtonElement
    retryButton.click()
    await flush()
    expect(mockedRequest).toHaveBeenCalledWith(
      'POST',
      'knowledge/embeddings/jobs/job_c/retry',
    )
  })

  it('精排开关独立提交且不触发构建', async () => {
    mockBackend()
    const { host } = mountCard()
    await flush()

    const toggle = host.querySelector('[data-testid="rerank-toggle"]') as HTMLInputElement
    expect(toggle.checked).toBe(true)
    toggle.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('PUT', 'config/rerank', { enabled: false })
    expect(
      mockedRequest.mock.calls.some(
        (call) => call[0] === 'POST' && call[1] === 'knowledge/embeddings/spaces',
      ),
    ).toBe(false)
  })

  it('后端未提供向量空间管理时声明式降级且仍展示外发提示', async () => {
    mockBackend({ spacesStatus: 503 })
    const { host } = mountCard()
    await flush()

    const text = host.textContent ?? ''
    expect(text).toContain('未提供向量空间管理')
    expect(text).toContain('远程 embedding 服务商')
  })
})
