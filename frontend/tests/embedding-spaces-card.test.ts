import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest, ApiError } from '../src/api/client'
import { library, type LibraryModel } from '../src/stores/modelAdmin'
import EmbeddingSpacesCard from '../src/views/settings/EmbeddingSpacesCard.vue'

vi.mock('../src/api/client', () => {
  class MockApiError extends Error {
    readonly kind: 'http' | 'network'
    readonly status: number
    readonly detail?: unknown
    readonly body?: Record<string, unknown>

    constructor(
      kind: 'http' | 'network',
      status: number,
      message: string,
      detail?: unknown,
      body?: Record<string, unknown>,
    ) {
      super(message)
      this.name = 'ApiError'
      this.kind = kind
      this.status = status
      this.detail = detail
      this.body = body
    }
  }
  return {
    apiRequest: vi.fn(),
    ApiError: MockApiError,
    authHeaders: vi.fn(() => undefined),
    currentApiBase: vi.fn(() => '/'),
    joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
    noteUnauthorized: vi.fn(),
  }
})

const mockedRequest = vi.mocked(apiRequest)

const mountedApps: Array<{ unmount: () => void }> = []

function mountCard(): { host: HTMLElement; unmount: () => void } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(EmbeddingSpacesCard)
  app.mount(host)
  let closed = false
  const entry = {
    unmount: () => {
      if (closed) return
      closed = true
      app.unmount()
    },
  }
  mountedApps.push(entry)
  return { host, unmount: entry.unmount }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
  await new Promise((resolve) => setTimeout(resolve, 0))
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
      job: {
        job_id: 'job_c',
        status: 'failed',
        processed: 0,
        total: 4,
        batch_size: 4,
        error: 'TimeoutError',
        error_code: 'upstream_timeout',
      },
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
  remote_egress: {
    enabled: true,
    notice: '构建或切换时，知识片段正文会发送到远程 embedding 服务商。',
  },
}

/** 暂停中的空间：暂停原因、最近检测时间与失败作业都由后端给出。 */
const pausedPayload = {
  active_space_id: 'vsp_p',
  spaces: [
    {
      space_id: 'vsp_p',
      provider: 'fake',
      model: 'fake-8',
      dimensions: 8,
      status: 'paused',
      chunks: 2,
      pause: { code: 'upstream_timeout', reason: '连续 3 批超时，构建已自动暂停' },
      last_probe_at: '2026-12-19T10:20:00+08:00',
      last_probe_ok: false,
      job: {
        job_id: 'job_p',
        status: 'failed',
        processed: 2,
        total: 10,
        batch_size: 1,
        error: 'TimeoutError',
        error_code: 'upstream_timeout',
      },
    },
  ],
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
  for (const app of mountedApps.splice(0)) {
    try {
      app.unmount()
    } catch {
      /* 已卸载 */
    }
  }
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

interface BackendOptions {
  spacesStatus?: number
  payload?: unknown
  /** 第二次起 GET spaces 的返回（例如检测成功后解除暂停）。 */
  payloadAfterProbe?: unknown
  probe?: unknown
  probeError?: unknown
  probePending?: boolean
  buildError?: unknown
}

function mockBackend(overrides?: BackendOptions): { resolveProbe: (value: unknown) => void } {
  let resolveProbe: (value: unknown) => void = () => undefined
  let probed = false
  mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
    if (method === 'GET' && path === 'knowledge/embeddings/spaces') {
      if (overrides?.spacesStatus === 503) {
        throw Object.assign(new Error('请求失败（HTTP 503）'), { status: 503 })
      }
      if (probed && overrides?.payloadAfterProbe) return overrides.payloadAfterProbe
      return overrides?.payload ?? spacesPayload
    }
    if (method === 'POST' && path === 'knowledge/embeddings/spaces') {
      if (overrides?.buildError) throw overrides.buildError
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
    if (method === 'POST' && path.endsWith('/probe')) {
      probed = true
      if (overrides?.probeError) throw overrides.probeError
      if (overrides?.probePending) {
        return new Promise((resolve) => {
          resolveProbe = resolve
        })
      }
      return overrides?.probe ?? { ok: true, dimensions: 8, elapsed_ms: 320 }
    }
    if (method === 'POST' && path.endsWith('/switch')) {
      const spaceId = path.split('/')[3]
      return {
        job_id: 'vsw_1',
        space_id: spaceId,
        kind: 'switch',
        status: 'queued',
        processed: 0,
        total: 0,
        batch_size: (body as { batch_size?: number } | undefined)?.batch_size ?? 1,
        error: null,
        requested: body,
      }
    }
    if (method === 'POST' && path === 'knowledge/embeddings/jobs/job_c/retry') {
      return { job_id: 'job_c', space_id: 'vsp_c', status: 'queued', processed: 0, total: 4, error: null }
    }
    return {}
  })
  return { resolveProbe: (value: unknown) => resolveProbe(value) }
}

function bodyTextWithoutDetails(element: Element): string {
  const clone = element.cloneNode(true) as Element
  clone.querySelectorAll('details').forEach((node) => node.remove())
  return clone.textContent ?? ''
}

describe('EmbeddingSpacesCard', () => {
  it('首次读取还没返回就关闭卡片时，迟到响应不再触发后续轮询', async () => {
    vi.useFakeTimers()
    let resolveFirst: (value: unknown) => void = () => undefined
    mockedRequest.mockImplementationOnce(
      () => new Promise((resolve) => { resolveFirst = resolve }),
    )
    mockedRequest.mockImplementation(async () => spacesPayload)

    const { unmount } = mountCard()
    await vi.advanceTimersByTimeAsync(0)
    expect(mockedRequest).toHaveBeenCalledTimes(1)

    unmount()
    resolveFirst(spacesPayload)
    await vi.advanceTimersByTimeAsync(0)
    await vi.advanceTimersByTimeAsync(3000)

    expect(mockedRequest).toHaveBeenCalledTimes(1)
  })

  it('轮询请求还没返回就关闭卡片时，迟到响应不再续上轮询', async () => {
    vi.useFakeTimers()
    let resolvePoll: (value: unknown) => void = () => undefined
    mockedRequest.mockResolvedValueOnce(spacesPayload)
    mockedRequest.mockImplementationOnce(
      () => new Promise((resolve) => { resolvePoll = resolve }),
    )

    const { unmount } = mountCard()
    await vi.advanceTimersByTimeAsync(0)
    expect(mockedRequest).toHaveBeenCalledTimes(1)

    await vi.advanceTimersByTimeAsync(1200)
    expect(mockedRequest).toHaveBeenCalledTimes(2)

    unmount()
    resolvePoll(spacesPayload)
    await vi.advanceTimersByTimeAsync(0)
    await vi.advanceTimersByTimeAsync(5000)

    expect(mockedRequest).toHaveBeenCalledTimes(2)
  })

  it('展示当前激活模型、空间状态、进度与远程外发提示', async () => {
    mockBackend()
    const { host } = mountCard()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'knowledge/embeddings/spaces')
    const text = host.textContent ?? ''
    expect(text).toContain('当前激活')
    expect(text).toContain('fake-8')
    expect(text).toContain('构建中')
    expect(text).toContain('25%')
    expect(text).toContain('远程 embedding 服务商')
  })

  it('三个控件都有可见标签，批大小默认 1 并写明只影响本次构建', async () => {
    mockBackend()
    const { host } = mountCard()
    await flush()

    const providerLabel = host.querySelector('label[for="embedding-provider"]')
    const modelLabel = host.querySelector('label[for="embedding-model"]')
    const batchLabel = host.querySelector('label[for="embedding-batch"]')
    expect(providerLabel?.textContent?.trim()).toBe('渠道')
    expect(modelLabel?.textContent?.trim()).toBe('embedding 模型')
    expect(batchLabel?.textContent?.trim()).toBe('批大小')

    const batchInput = host.querySelector(
      '[data-testid="embedding-batch-input"]',
    ) as HTMLInputElement
    expect(batchInput.value).toBe('1')
    // 标签可见：不是 placeholder / aria-label 兜底
    expect(batchInput.getAttribute('placeholder')).toBeNull()
    const batchNote = host.querySelector('[data-testid="embedding-batch-note"]')?.textContent ?? ''
    expect(batchNote).toContain('默认 1')
    expect(batchNote).toContain('只影响本次构建或切换补齐每次请求发送多少片段')
    expect(batchNote).toContain('越大越快但更容易超时或触发上游长度限制')
    expect(batchNote).toContain('不影响向量结果')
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
      batch_size: 1,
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
      { batch_size: 1 },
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

  it('检测成功展示维度与耗时，检测中禁用按钮避免连点', async () => {
    const backend = mockBackend({ probePending: true })
    const { host } = mountCard()
    await flush()

    // 目标空间 = 当前激活的 fake-8
    const probeButton = host.querySelector(
      '[data-testid="embedding-probe"]',
    ) as HTMLButtonElement
    expect(probeButton.disabled).toBe(false)

    probeButton.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith(
      'POST',
      'knowledge/embeddings/spaces/vsp_a/probe',
    )
    // 请求在途：按钮禁用，避免连点
    expect(probeButton.disabled).toBe(true)
    expect(probeButton.textContent).toContain('检测中')

    backend.resolveProbe({ ok: true, dimensions: 8, elapsed_ms: 320 })
    await flush()
    const settled = host.querySelector('[data-testid="embedding-probe"]') as HTMLButtonElement
    expect(settled.disabled).toBe(false)
    expect(settled.textContent).toContain('检测')
  })

  it('检测成功展示成功、维度与耗时，并可继续构建', async () => {
    mockBackend({ probe: { ok: true, dimensions: 8, elapsed_ms: 320 } })
    const { host } = mountCard()
    await flush()

    ;(host.querySelector('[data-testid="embedding-probe"]') as HTMLButtonElement).click()
    await flush()

    const result = host.querySelector('[data-testid="embedding-probe-result"]')
    const text = result?.textContent ?? ''
    expect(text).toContain('检测成功')
    expect(text).toContain('fake-8')
    expect(text).toContain('维度 8')
    expect(text).toContain('耗时 320 ms')
    expect(
      (host.querySelector('[data-testid="embedding-build"]') as HTMLButtonElement).disabled,
    ).toBe(false)
    expect(host.querySelector('[data-testid="embedding-pause-banner"]')).toBeNull()
  })

  it('检测失败展示中文原因与错误码详情，不直接显示异常类名', async () => {
    mockBackend({
      probe: {
        ok: false,
        error_code: 'upstream_timeout',
        error_label: '',
        reason: 'TimeoutError',
        elapsed_ms: 4200,
      },
    })
    const { host } = mountCard()
    await flush()

    ;(host.querySelector('[data-testid="embedding-probe"]') as HTMLButtonElement).click()
    await flush()

    const result = host.querySelector('[data-testid="embedding-probe-result"]') as HTMLElement
    const visible = bodyTextWithoutDetails(result)
    expect(visible).toContain('检测失败')
    expect(visible).toContain('上游超时')
    expect(visible).toContain('耗时 4200 ms')
    expect(visible).not.toContain('TimeoutError')
    expect(result.querySelector('details')?.textContent).toContain('upstream_timeout')
  })

  it('空间暂停时显示横幅与最近检测时间，开始构建禁用并说明先检测', async () => {
    mockBackend({ payload: pausedPayload, payloadAfterProbe: spacesPayload })
    const { host } = mountCard()
    await flush()

    const banner = host.querySelector('[data-testid="embedding-pause-banner"]') as HTMLElement
    expect(banner).not.toBeNull()
    const text = banner.textContent ?? ''
    expect(text).toContain('已暂停')
    expect(text).toContain('连续 3 批超时，构建已自动暂停')
    expect(text).toContain('最近检测：')
    expect(text).toContain('失败')
    expect(text).toContain('先点「检测」')

    const buildButton = host.querySelector(
      '[data-testid="embedding-build"]',
    ) as HTMLButtonElement
    expect(buildButton.disabled).toBe(true)

    // 暂停时点击构建不发请求，只提示先检测
    buildButton.click()
    await flush()
    expect(
      mockedRequest.mock.calls.some(
        (call) => call[0] === 'POST' && call[1] === 'knowledge/embeddings/spaces',
      ),
    ).toBe(false)

    // 检测成功 → 后端解除暂停（第二次 GET 返回未暂停数据）
    ;(host.querySelector('[data-testid="embedding-probe"]') as HTMLButtonElement).click()
    await flush()
    expect(mockedRequest).toHaveBeenCalledWith(
      'POST',
      'knowledge/embeddings/spaces/vsp_p/probe',
    )
    expect(host.querySelector('[data-testid="embedding-pause-banner"]')).toBeNull()
    expect(
      (host.querySelector('[data-testid="embedding-build"]') as HTMLButtonElement).disabled,
    ).toBe(false)
    expect(
      host.querySelector('[data-testid="embedding-probe-result"]')?.textContent,
    ).toContain('检测成功')
  })

  it('作业错误按 error_code 显示中文，技术串只进详情', async () => {
    mockBackend()
    const { host } = mountCard()
    await flush()

    const rowError = host.querySelector('[data-testid="embedding-job-error"]') as HTMLElement
    const visible = bodyTextWithoutDetails(rowError)
    expect(visible).toContain('上游超时')
    expect(visible).not.toContain('TimeoutError')
    expect(visible).not.toContain('upstream_timeout')
    const row = rowError.closest('[data-testid="embedding-space-row"]') as HTMLElement
    const detail = row.querySelector('details')?.textContent ?? ''
    expect(detail).toContain('upstream_timeout')
    expect(detail).toContain('TimeoutError')
  })

  it('构建失败时用人话说明，错误码放详情', async () => {
    mockBackend({
      buildError: new ApiError(
        'http',
        400,
        '请求失败（HTTP 400）：invalid_batch_size',
        undefined,
        { error: 'invalid_batch_size' },
      ),
    })
    const { host } = mountCard()
    await flush()

    ;(host.querySelector('[data-testid="embedding-build"]') as HTMLButtonElement).click()
    await flush()

    const alert = host.querySelector('[data-testid="embedding-action-error"]') as HTMLElement
    const visible = bodyTextWithoutDetails(alert)
    expect(visible).toContain('批大小无效')
    expect(visible).not.toContain('invalid_batch_size')
    expect(alert.querySelector('details')?.textContent).toContain('invalid_batch_size')
  })

  it('新错误契约（error + detail）：正文用 detail，错误码只进详情', async () => {
    mockBackend({
      buildError: new ApiError(
        'http',
        400,
        '请求失败（HTTP 400）：服务端拒绝了这次构建：知识片段过多',
        undefined,
        { error: 'space_overloaded', detail: '服务端拒绝了这次构建：知识片段过多' },
      ),
    })
    const { host } = mountCard()
    await flush()

    ;(host.querySelector('[data-testid="embedding-build"]') as HTMLButtonElement).click()
    await flush()

    const alert = host.querySelector('[data-testid="embedding-action-error"]') as HTMLElement
    const visible = bodyTextWithoutDetails(alert)
    expect(visible).toContain('知识片段过多')
    expect(visible).not.toContain('space_overloaded')
    expect(alert.querySelector('details')?.textContent).toContain('space_overloaded')
  })

  it('有作业在跑时改批大小会提示取消旧任务并按新批大小继续', async () => {
    const running = {
      ...spacesPayload,
      spaces: [
        spacesPayload.spaces[0],
        {
          ...spacesPayload.spaces[1],
          job: {
            job_id: 'job_b',
            status: 'running',
            processed: 1,
            total: 4,
            batch_size: 4,
            error: null,
          },
        },
      ],
    }
    mockBackend({ payload: running })
    const { host } = mountCard()
    await flush()

    expect(host.querySelector('[data-testid="embedding-batch-hint"]')).toBeNull()

    const batchInput = host.querySelector(
      '[data-testid="embedding-batch-input"]',
    ) as HTMLInputElement
    batchInput.value = '8'
    batchInput.dispatchEvent(new Event('input'))
    await flush()

    const hint = host.querySelector('[data-testid="embedding-batch-hint"]')?.textContent ?? ''
    expect(hint).toContain('取消旧任务')
    expect(hint).toContain('批大小 8')
    expect(hint).toContain('继续未完成部分')

    ;(host.querySelector('[data-testid="embedding-build"]') as HTMLButtonElement).click()
    await flush()

    const buildCall = mockedRequest.mock.calls.find(
      (call) => call[0] === 'POST' && call[1] === 'knowledge/embeddings/spaces',
    )
    expect(buildCall?.[2]).toEqual(expect.objectContaining({ batch_size: 8 }))
    const note = host.querySelector('[data-testid="embedding-build-note"]')?.textContent ?? ''
    expect(note).toContain('旧任务已取消')
    expect(note).toContain('批大小 8')
  })

  it('被取消的作业显示「已取消」而不是旧进度', async () => {
    mockBackend({
      payload: {
        ...spacesPayload,
        spaces: [
          spacesPayload.spaces[0],
          {
            ...spacesPayload.spaces[1],
            status: 'ready',
            job: {
              job_id: 'job_old',
              status: 'cancelled',
              processed: 1,
              total: 4,
              batch_size: 4,
              error: null,
            },
          },
        ],
      },
    })
    const { host } = mountCard()
    await flush()

    const rows = host.querySelectorAll('[data-testid="embedding-space-row"]')
    const cancelled = rows[1] as HTMLElement
    expect(cancelled.textContent).toContain('上次构建已取消')
    expect(cancelled.textContent).not.toContain('25%')
  })

  it('显示默认空间标记与每个空间绑定的知识库', async () => {
    mockBackend({
      payload: {
        ...spacesPayload,
        default_space_id: 'vsp_a',
        spaces: [
          {
            ...spacesPayload.spaces[0],
            is_default: true,
            libraries: ['default', 'notes'],
            library_count: 2,
          },
          {
            ...spacesPayload.spaces[1],
            is_default: false,
            libraries: [],
            library_count: 0,
          },
        ],
      },
    })
    const { host } = mountCard()
    await flush()

    const rows = host.querySelectorAll('[data-testid="embedding-space-row"]')
    expect(rows[0].querySelector('[data-testid="embedding-default-badge"]')?.textContent)
      .toContain('默认空间')
    const bound = rows[0].querySelector('[data-testid="embedding-space-libraries"]')?.textContent || ''
    expect(bound).toContain('2 个知识库')
    expect(bound).toContain('default')
    expect(bound).toContain('notes')
    expect(rows[1].querySelector('[data-testid="embedding-default-badge"]')).toBeNull()
    expect(rows[1].querySelector('[data-testid="embedding-space-libraries"]')?.textContent)
      .toContain('未被知识库单独绑定')
  })

  it('default_space_id 与旧键 active_space_id 不一致时以默认空间为准', async () => {
    mockBackend({
      payload: {
        ...spacesPayload,
        active_space_id: 'vsp_a',
        default_space_id: 'vsp_d',
      },
    })
    const { host } = mountCard()
    await flush()

    const activeLine = host.querySelector('[data-testid="embedding-active-model"]')
    expect(activeLine?.textContent).toContain('fake-24')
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


describe('EmbeddingSpacesCard 多 active 空间', () => {
  it('默认空间与已绑定的 active 空间并存：非默认行展示模型维度并可设为默认空间', async () => {
    mockBackend({
      payload: {
        active_space_id: 'vsp_a',
        default_space_id: 'vsp_a',
        spaces: [
          {
            ...spacesPayload.spaces[0],
            status: 'active',
            is_default: true,
            libraries: [],
            library_names: [],
            library_count: 0,
          },
          {
            ...spacesPayload.spaces[0],
            space_id: 'vsp_bound',
            model: 'fake-16',
            dimensions: 16,
            status: 'active',
            is_default: false,
            libraries: ['notes'],
            library_names: ['笔记库'],
            library_count: 1,
          },
        ],
        remote_egress: spacesPayload.remote_egress,
      },
    })
    const { host } = mountCard()
    await flush()

    const rows = host.querySelectorAll('[data-testid="embedding-space-row"]')
    const defaultRow = rows[0] as HTMLElement
    const boundRow = rows[1] as HTMLElement
    // 默认行：顶部「当前激活」已展示模型，行内不重复；默认行不提供设为默认按钮
    expect(defaultRow.querySelector('[data-testid="embedding-default-badge"]')?.textContent)
      .toContain('默认空间')
    expect(defaultRow.textContent).not.toContain('fake-8')
    expect(defaultRow.querySelector('[data-testid="embedding-switch"]')).toBeNull()
    // 非默认 active 行：展示模型与维度、可读绑定库名、有「设为默认空间」入口
    expect(boundRow.querySelector('[data-testid="embedding-default-badge"]')).toBeNull()
    expect(boundRow.textContent).toContain('fake-16')
    expect(boundRow.textContent).toContain('16 维')
    expect(boundRow.textContent).toContain('笔记库')
    const switchBtn = boundRow.querySelector(
      '[data-testid="embedding-switch"]') as HTMLButtonElement
    expect(switchBtn).not.toBeNull()
    expect(switchBtn.textContent).toContain('设为默认空间')

    switchBtn.click()
    await flush()
    expect(mockedRequest).toHaveBeenCalledWith(
      'POST',
      'knowledge/embeddings/spaces/vsp_bound/switch',
      { batch_size: 1 },
    )
  })

  it('绑定库名称优先显示 library_names（缺省回退内部 ID）', async () => {
    mockBackend({
      payload: {
        ...spacesPayload,
        spaces: [
          {
            ...spacesPayload.spaces[0],
            is_default: true,
            libraries: ['default', 'notes'],
            library_names: ['默认知识库', '笔记'],
            library_count: 2,
          },
        ],
      },
    })
    const { host } = mountCard()
    await flush()

    const text = host.querySelector(
      '[data-testid="embedding-space-libraries"]')?.textContent || ''
    expect(text).toContain('默认知识库')
    expect(text).toContain('笔记')
    expect(text).not.toContain('default')
  })
})

describe('EmbeddingSpacesCard 切换作业与模型不可用提示', () => {
  it('切换在后台进行时展示补齐进度并禁用切换按钮', async () => {
    mockBackend({
      payload: {
        ...spacesPayload,
        spaces: [
          { ...spacesPayload.spaces[0], is_default: true },
          {
            ...spacesPayload.spaces[3],
            space_id: 'vsp_sw',
            status: 'ready',
            job: {
              job_id: 'vsw_1',
              kind: 'switch',
              status: 'running',
              processed: 1,
              total: 4,
              error: null,
            },
          },
        ],
      },
    })
    const { host } = mountCard()
    await flush()

    const rows = host.querySelectorAll('[data-testid="embedding-space-row"]')
    const switchRow = rows[1] as HTMLElement
    expect(switchRow.textContent).toContain('1/4 · 25%')
    const button = switchRow.querySelector(
      '[data-testid="embedding-switch"]') as HTMLButtonElement
    expect(button.disabled).toBe(true)
    expect(button.textContent).toContain('切换中')
  })

  it('绑定的模型渠道已移除时标出模型不可用并提醒退回关键词检索', async () => {
    mockBackend({
      payload: {
        ...spacesPayload,
        spaces: [
          {
            ...spacesPayload.spaces[0],
            model_available: false,
          },
        ],
      },
    })
    const { host } = mountCard()
    await flush()

    expect(host.querySelector('[data-testid="embedding-model-unavailable"]')?.textContent)
      .toContain('模型不可用')
    expect(host.querySelector('[data-testid="embedding-model-unavailable-hint"]')?.textContent)
      .toContain('关键词')
  })
})
