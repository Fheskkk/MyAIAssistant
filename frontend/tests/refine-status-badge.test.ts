import { createApp, type Component } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('vue-router', () => ({
  RouterLink: { template: '<a><slot /></a>' },
}))

const apiRequest = vi.fn()
vi.mock('../src/api/client', () => ({
  apiRequest: (...args: unknown[]) => apiRequest(...args),
}))

import RefineStatusBadge from '../src/components/RefineStatusBadge.vue'
import { refineStatus, refineStatusError } from '../src/stores/refineStatus'

let mounted: ReturnType<typeof createApp> | null = null

function mount(component: Component): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(component)
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

const idlePipeline = {
  state: 'idle', processed: 0, total: null, pending: 0,
  started_at: null, finished_at: null, message: null, error: null,
}

function body(soul: object) {
  return {
    updated_at: '2026-12-10T20:00:00+08:00',
    nightly_at: '03:33',
    pipelines: { soul },
  }
}

beforeEach(() => {
  apiRequest.mockReset()
  refineStatus.value = null
  refineStatusError.value = ''
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
})

describe('提炼状态徽标', () => {
  it('提炼运行中显示进度条与已处理/总数', async () => {
    apiRequest.mockResolvedValue(body({
      ...idlePipeline, state: 'running', processed: 3, total: 10, pending: 7,
      started_at: '2026-12-10T20:00:00+08:00',
    }))
    const host = mount(RefineStatusBadge)
    await flush()

    expect(apiRequest).toHaveBeenCalledWith('GET', 'monitor/refine/status')
    const badge = host.querySelector('[data-testid="refine-status-badge"]')
    expect(badge?.textContent).toContain('灵魂提炼 3/10')
    expect(badge?.querySelector('.refine-fill')).toBeTruthy()
  })

  it('空闲时不渲染徽标，不打扰用户', async () => {
    apiRequest.mockResolvedValue(body({ ...idlePipeline }))
    const host = mount(RefineStatusBadge)
    await flush()

    expect(host.querySelector('[data-testid="refine-status-badge"]')).toBeNull()
  })

  it('渠道冷却显示等待态', async () => {
    apiRequest.mockResolvedValue(body({
      ...idlePipeline, state: 'waiting', processed: 2, total: 8, pending: 6,
      message: '渠道冷却，等待自动续跑',
    }))
    const host = mount(RefineStatusBadge)
    await flush()

    expect(host.querySelector('[data-testid="refine-status-badge"]')?.textContent)
      .toContain('灵魂提炼等待中')
  })

  it('失败时显示异常态与错误提示', async () => {
    apiRequest.mockResolvedValue(body({
      ...idlePipeline, state: 'attention', error: 'batch_failed',
      message: '2 个批次失败',
    }))
    const host = mount(RefineStatusBadge)
    await flush()

    const badge = host.querySelector('[data-testid="refine-status-badge"]')
    expect(badge?.textContent).toContain('灵魂提炼异常')
    expect(badge?.getAttribute('title')).toContain('batch_failed')
  })

  it('完全没有 pipelines 字段时不渲染徽标也不报错', async () => {
    apiRequest.mockResolvedValue({ updated_at: null, nightly_at: '03:33' })
    const host = mount(RefineStatusBadge)
    await flush()

    expect(refineStatusError.value).toBe('')
    expect(refineStatus.value?.pipelines).toEqual({})
    expect(host.querySelector('[data-testid="refine-status-badge"]')).toBeNull()
  })
})
