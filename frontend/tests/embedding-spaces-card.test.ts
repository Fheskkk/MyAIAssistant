import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest, ApiError } from '../src/api/client'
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
  if (vi.isFakeTimers()) {
    // 假定时器下用 advance(0) 冲刷微任务与 0 延时回调（真 setTimeout 不会跑）
    await vi.advanceTimersByTimeAsync(0)
    return
  }
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
  await new Promise((resolve) => setTimeout(resolve, 0))
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

/** 当前使用中的空间（默认 active）+ 两个旧模型的归档空间（向量已清空）。 */
const activePayload = {
  default_space_id: 'vsp_a',
  spaces: [
    {
      space_id: 'vsp_a',
      provider: 'fake',
      model: 'fake-8',
      dimensions: 8,
      metric: 'cosine',
      status: 'active',
      is_default: true,
      chunks: 3,
      job: { job_id: 'job_a', status: 'ready', processed: 3, total: 3, error: null },
    },
    { space_id: 'vsp_old1', provider: 'fake', model: 'fake-16', dimensions: 16, status: 'archived', chunks: 0, job: null },
    { space_id: 'vsp_old2', provider: 'fake', model: 'fake-24', dimensions: 24, status: 'archived', chunks: 0, job: null },
  ],
  remote_egress: {
    enabled: true,
    notice: '重建时，知识片段正文会发送到远程向量模型服务商。',
  },
}

/** 启动对账后的形态：旧默认已归档，新模型空间 ready + 切换作业在跑。 */
const rebuildingPayload = {
  default_space_id: null,
  spaces: [
    {
      space_id: 'vsp_new',
      provider: 'fake',
      model: 'fake-16',
      dimensions: 16,
      status: 'ready',
      is_default: false,
      chunks: 0,
      job: { job_id: 'vsw_1', kind: 'switch', status: 'running', processed: 2, total: 10, error: null },
    },
  ],
}
const rebuiltPayload = {
  default_space_id: 'vsp_new',
  spaces: [
    {
      space_id: 'vsp_new',
      provider: 'fake',
      model: 'fake-16',
      dimensions: 16,
      status: 'active',
      is_default: true,
      chunks: 10,
      job: { job_id: 'vsw_1', kind: 'switch', status: 'ready', processed: 10, total: 10, error: null },
    },
    { space_id: 'vsp_a', provider: 'fake', model: 'fake-8', dimensions: 8, status: 'archived', chunks: 0, job: null },
  ],
}

/** 暂停中的空间：暂停原因、最近检测时间与失败作业都由后端给出。 */
const pausedPayload = {
  default_space_id: 'vsp_p',
  spaces: [
    {
      space_id: 'vsp_p',
      provider: 'fake',
      model: 'fake-8',
      dimensions: 8,
      status: 'active',
      is_default: true,
      chunks: 2,
      pause: { code: 'upstream_timeout', reason: '连续 3 批超时，重建已自动暂停' },
      last_probe_at: '2026-12-19T10:20:00+08:00',
      last_probe_ok: false,
      job: {
        job_id: 'job_p',
        kind: 'switch',
        status: 'failed',
        processed: 2,
        total: 10,
        error: 'TimeoutError',
        error_code: 'upstream_timeout',
      },
    },
  ],
}
const resumedPayload = {
  default_space_id: 'vsp_p',
  spaces: [
    {
      space_id: 'vsp_p',
      provider: 'fake',
      model: 'fake-8',
      dimensions: 8,
      status: 'active',
      is_default: true,
      chunks: 2,
      last_probe_at: '2026-12-19T11:00:00+08:00',
      last_probe_ok: true,
      job: null,
    },
  ],
}

beforeEach(() => {
  mockedRequest.mockReset()
  vi.stubGlobal('fetch', vi.fn())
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
  /** 第二次起 GET spaces 的返回（例如检测成功后解除暂停 / 重建完成后）。 */
  payloadAfterAction?: unknown
  probe?: unknown
  probeError?: unknown
  probePending?: boolean
  retryError?: unknown
}

function mockBackend(overrides?: BackendOptions): { resolveProbe: (value: unknown) => void } {
  let resolveProbe: (value: unknown) => void = () => undefined
  let acted = false
  mockedRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
    if (method === 'GET' && path === 'knowledge/embeddings/spaces') {
      if (overrides?.spacesStatus === 503) {
        throw Object.assign(new Error('请求失败（HTTP 503）'), { status: 503 })
      }
      if (acted && overrides?.payloadAfterAction) return overrides.payloadAfterAction
      return overrides?.payload ?? activePayload
    }
    if (method === 'POST' && path.endsWith('/probe')) {
      acted = true
      if (overrides?.probeError) throw overrides.probeError
      if (overrides?.probePending) {
        return new Promise((resolve) => {
          resolveProbe = resolve
        })
      }
      return overrides?.probe ?? { ok: true, dimensions: 8, elapsed_ms: 320 }
    }
    if (method === 'POST' && path === 'knowledge/embeddings/jobs/job_p/retry') {
      acted = true
      if (overrides?.retryError) throw overrides.retryError
      return { job_id: 'job_p', space_id: 'vsp_p', kind: 'switch', status: 'queued', processed: 2, total: 10, error: null }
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

describe('EmbeddingSpacesCard（向量模型状态卡）', () => {
  it('展示来自配置的当前模型、空间状态、已存向量数、归档数量与远程外发提示；不出现构建/切换/选模型控件', async () => {
    mockBackend()
    const { host, unmount } = mountCard()
    await flush()

    expect(host.querySelector('[data-testid="embedding-egress-notice"]')?.textContent)
      .toContain('重建时，知识片段正文会发送到远程向量模型服务商')
    const current = host.querySelector('[data-testid="embedding-active-model"]')
    expect(current?.textContent).toContain('fake/fake-8')
    expect(current?.textContent).toContain('8 维')
    expect(host.querySelector('[data-testid="embedding-status-label"]')?.textContent).toContain('当前使用')
    expect(current?.textContent).toContain('已存 3 条资料的向量')
    expect(host.querySelector('[data-testid="embedding-archived-count"]')?.textContent).toContain('另有 2 个旧模型的空间已归档')
    expect(host.querySelector('[data-testid="embedding-config-hint"]')?.textContent).toContain('roles.embedding')

    // 配置托管：没有渠道/模型下拉、批大小、开始构建、设为默认空间
    expect(host.querySelector('select')).toBeNull()
    expect(host.querySelector('[data-testid="embedding-build"]')).toBeNull()
    expect(host.querySelector('[data-testid="embedding-switch"]')).toBeNull()
    expect(host.querySelector('[data-testid="embedding-provider-select"]')).toBeNull()
    // 已完成的作业不显示历史进度
    expect(host.querySelector('[data-testid="embedding-progress"]')).toBeNull()
    unmount()
  })

  it('重建中（启动对账后 ready + 切换作业在跑）：显示进度并轮询，完成后停止轮询', async () => {
    vi.useFakeTimers()
    let gets = 0
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'knowledge/embeddings/spaces') {
        gets += 1
        return gets >= 3 ? rebuiltPayload : rebuildingPayload
      }
      return {}
    })
    const { host, unmount } = mountCard()
    await flush()

    expect(host.querySelector('[data-testid="embedding-active-model"]')?.textContent).toContain('fake/fake-16')
    expect(host.querySelector('[data-testid="embedding-status-label"]')?.textContent).toContain('重建中')
    expect(host.querySelector('[data-testid="embedding-progress"]')?.textContent).toBe('2/10 · 20%')
    expect(gets).toBe(1)

    await vi.advanceTimersByTimeAsync(1200)
    await flush()
    expect(gets).toBe(2)
    await vi.advanceTimersByTimeAsync(1200)
    await flush()
    expect(gets).toBe(3)
    expect(host.querySelector('[data-testid="embedding-progress"]')).toBeNull()
    expect(host.querySelector('[data-testid="embedding-status-label"]')?.textContent).toContain('当前使用')
    expect(host.querySelector('[data-testid="embedding-archived-count"]')?.textContent).toContain('另有 1 个旧模型的空间已归档')

    await vi.advanceTimersByTimeAsync(5000)
    expect(gets).toBe(3)
    unmount()
  })

  it('暂停时显示横幅与最近检测时间；点「检测」成功后解除暂停并展示检测结果', async () => {
    const backend = mockBackend({ payload: pausedPayload, payloadAfterAction: resumedPayload, probePending: true })
    const { host, unmount } = mountCard()
    await flush()

    const banner = host.querySelector('[data-testid="embedding-pause-banner"]')
    expect(banner?.textContent).toContain('已暂停')
    expect(banner?.textContent).toContain('连续 3 批超时，重建已自动暂停')
    expect(banner?.textContent).toContain('最近检测：')
    expect(banner?.textContent).toContain('失败')
    // 失败作业：错误按错误码给中文，技术串只进详情；暂停期间重试不可用（先检测）
    const error = host.querySelector('[data-testid="embedding-job-error"]')
    expect(error?.textContent).toContain('模型服务超时')
    expect(bodyTextWithoutDetails(host)).not.toContain('TimeoutError')
    expect(host.querySelector('[data-testid="embedding-retry"]')).not.toBeNull()

    const probeButton = host.querySelector<HTMLButtonElement>('[data-testid="embedding-probe"]')
    expect(probeButton?.textContent).toContain('检测')
    probeButton?.click()
    await flush()
    expect(probeButton?.textContent).toContain('检测中…')
    expect(host.querySelector('[data-testid="embedding-probe"]')).toHaveProperty('disabled', true)

    backend.resolveProbe({ ok: true, dimensions: 8, elapsed_ms: 180 })
    await flush()

    const result = host.querySelector('[data-testid="embedding-probe-result"]')
    expect(result?.textContent).toContain('检测成功')
    expect(result?.textContent).toContain('维度 8')
    expect(host.querySelector('[data-testid="embedding-pause-banner"]')).toBeNull()
    expect(host.querySelector('[data-testid="embedding-row-last-probe"]')?.textContent).toContain('成功')
    // 检测只发一条最小请求，路径指向当前空间
    const probeCalls = mockedRequest.mock.calls.filter(([method, path]) => method === 'POST' && String(path).endsWith('/probe'))
    expect(probeCalls).toHaveLength(1)
    expect(String(probeCalls[0]?.[1])).toBe('knowledge/embeddings/spaces/vsp_p/probe')
    unmount()
  })

  it('重建失败时「重试」提交作业接口；暂停未解除被拒时用人话说明', async () => {
    vi.useFakeTimers()
    mockBackend({
      payload: pausedPayload,
      // 暂停未解除时后端拒绝重试：400 embedding_paused
      retryError: new ApiError('http', 400, '请求失败（HTTP 400）', '向量空间已暂停，请先检测可用性', { error: 'embedding_paused' }),
    })
    const { host, unmount } = mountCard()
    await flush()

    host.querySelector<HTMLButtonElement>('[data-testid="embedding-retry"]')?.click()
    await flush()

    const actionError = host.querySelector('[data-testid="embedding-action-error"]')
    expect(actionError?.textContent).toContain('向量空间已暂停：请先点「检测」')
    expect(bodyTextWithoutDetails(host)).not.toContain('embedding_paused')
    expect(mockedRequest.mock.calls.some(([method, path]) => (
      method === 'POST' && String(path) === 'knowledge/embeddings/jobs/job_p/retry'
    ))).toBe(true)
    unmount()
  })

  it('后端未提供向量空间管理时声明式降级且仍展示外发提示；没有任何空间时指向配置文件', async () => {
    mockBackend({ spacesStatus: 503 })
    const first = mountCard()
    await flush()
    expect(first.host.textContent).toContain('当前服务不支持向量空间状态查询')
    expect(first.host.querySelector('[data-testid="embedding-egress-notice"]')).not.toBeNull()
    first.unmount()

    mockedRequest.mockReset()
    mockedRequest.mockResolvedValue({ spaces: [] })
    const second = mountCard()
    await flush()
    expect(second.host.querySelector('[data-testid="embedding-empty"]')?.textContent).toContain('roles.embedding')
    second.unmount()
  })

  it('轮询请求还没返回就关闭卡片时，迟到响应不再续上轮询', async () => {
    vi.useFakeTimers()
    let resolveGet: (value: unknown) => void = () => undefined
    let gets = 0
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'GET' && path === 'knowledge/embeddings/spaces') {
        gets += 1
        if (gets === 1) return rebuildingPayload
        return new Promise((resolve) => {
          resolveGet = resolve
        })
      }
      return {}
    })
    const { unmount } = mountCard()
    await flush()
    expect(gets).toBe(1)

    await vi.advanceTimersByTimeAsync(1200)
    expect(gets).toBe(2)
    unmount()
    resolveGet(rebuiltPayload)
    await flush()

    await vi.advanceTimersByTimeAsync(5000)
    expect(gets).toBe(2)
  })
})
