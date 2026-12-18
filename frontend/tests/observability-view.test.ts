import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import ObservabilityView from '../src/views/ObservabilityView.vue'

vi.mock('../src/api/client', () => ({ apiRequest: vi.fn() }))

const mockedRequest = vi.mocked(apiRequest)

function mountView(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(ObservabilityView).mount(host)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

function run(overrides: Record<string, unknown> = {}) {
  return {
    ts: '2026-11-24T08:00:00+08:00',
    triggered_at: '2026-11-24T07:59:59+08:00',
    fire_at: '2026-11-24T07:59:59+08:00',
    intention_ref: 'int_task',
    state: 'completed',
    verdict: 'message',
    rounds_used: 2,
    max_rounds: 8,
    model: 'fake-task',
    result_ref: 'evt_msg',
    duration_ms: 250,
    reason: null,
    ...overrides,
  }
}

beforeEach(() => {
  mockedRequest.mockReset()
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('ObservabilityView 定时任务运行', () => {
  it('加载中显示独立骨架，不发额外请求', async () => {
    mockedRequest.mockReturnValue(new Promise(() => undefined) as never)
    const host = mountView()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'monitor/tasks')
    expect(host.querySelector('[data-testid="tasks-loading"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="tasks-empty"]')).toBeNull()
  })

  it('completed 运行展示触发时间、状态、模型/预算与结果引用', async () => {
    mockedRequest.mockResolvedValue({ total: 1, runs: [run()] } as never)
    const host = mountView()
    await flush()

    expect(host.querySelector('[data-testid="task-run-row"]')).toBeTruthy()
    expect(host.textContent).toContain('已完成')
    expect(host.textContent).toContain('2026-11-24 07:59:59')
    expect(host.textContent).toContain('2/8')
    expect(host.textContent).toContain('fake-task')
    expect(host.textContent).toContain('evt_msg')
  })

  it('running 状态显示运行中', async () => {
    mockedRequest.mockResolvedValue({
      total: 1,
      runs: [run({ state: 'running', result_ref: null, duration_ms: null })],
    } as never)
    const host = mountView()
    await flush()

    expect(host.textContent).toContain('运行中')
    expect(host.textContent).not.toContain('已完成')
  })

  it('skipped 状态显示已跳过与理由', async () => {
    mockedRequest.mockResolvedValue({
      total: 1,
      runs: [run({ state: 'skipped', verdict: 'skip', reason: '今天已执行', result_ref: null })],
    } as never)
    const host = mountView()
    await flush()

    expect(host.textContent).toContain('已跳过')
    expect(host.textContent).toContain('今天已执行')
  })

  it('degraded 状态显示降级', async () => {
    mockedRequest.mockResolvedValue({
      total: 1,
      runs: [run({ state: 'degraded', verdict: 'degraded', result_ref: 'evt_deg' })],
    } as never)
    const host = mountView()
    await flush()

    expect(host.textContent).toContain('降级')
    expect(host.textContent).toContain('evt_deg')
  })

  it('空数据展示独立空态', async () => {
    mockedRequest.mockResolvedValue({ total: 0, runs: [] } as never)
    const host = mountView()
    await flush()

    expect(host.querySelector('[data-testid="tasks-empty"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="task-run-row"]')).toBeNull()
  })

  it('请求失败显示错误条且不伪造运行记录', async () => {
    mockedRequest.mockRejectedValue(new Error('network down') as never)
    const host = mountView()
    await flush()

    expect(host.querySelector('[data-testid="error-banner"]')).toBeTruthy()
    expect(host.textContent).toContain('network down')
    expect(host.querySelector('[data-testid="task-run-row"]')).toBeNull()
  })
})
