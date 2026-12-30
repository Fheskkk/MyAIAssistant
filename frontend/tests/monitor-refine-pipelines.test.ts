import { createApp, type App } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import { refineStatus, refineStatusError } from '../src/stores/refineStatus'
import SettingsMonitorPage from '../src/views/settings/SettingsMonitorPage.vue'

vi.mock('../src/api/client', () => ({ apiRequest: vi.fn() }))

const mockedRequest = vi.mocked(apiRequest)

const quiet = { last_run_ts: null, outputs_total: 0, outputs_24h: 0, outputs_7d: 0 }
const busy = {
  last_run_ts: '2026-12-12T21:00:00+08:00', outputs_total: 6, outputs_24h: 2, outputs_7d: 5,
}
const idleRuntime = {
  state: 'idle', processed: 0, total: null, pending: 0,
  started_at: null, finished_at: null, message: null, error: null,
}

const cursor = { date: '2026-12-12', line: 5, lag_events: 2 }
const baseProjections = {
  head: { date: '2026-12-12', line: 7 },
  soul_cursor: { events: cursor },
  snapshot: { present: false, last_applied: null, tail_ts: null, mtime: null },
  folded_sessions_count: null,
  intention: {
    open: 0, done: 0, cancelled: 0, watermark_event_id: null, watermark_ts: null, materialized_at: null,
  },
  throttle: { fires_total: 0, last_fire_per_topic: [] },
}

let responses: Record<string, unknown> = {}
let mounted: App | null = null

function defaults(path: string): unknown {
  if (path === 'monitor/eventstream') {
    return {
      total: 0, total_bytes: 0, day_count: 0, first_day: null, last_day: null,
      last_event_ts: null, by_type: {}, days: [],
    }
  }
  if (path === 'monitor/projections') return baseProjections
  if (path === 'monitor/refine') return { pipelines: {} }
  if (path === 'monitor/refine/status') {
    return { updated_at: null, nightly_at: '03:33', pipelines: { soul: idleRuntime } }
  }
  if (path.startsWith('monitor/llm')) {
    return {
      window: '24h', total: 0, calls: 0, errors: 0, error_rate: 0, avg_latency_ms: null,
      out_chars: 0, tokens: null, source_present: false, by_role: {}, by_model: {},
      latency_buckets: [], scan: { files: 0, lines: 0, malformed_lines: 0, truncated: false },
    }
  }
  if (path === 'monitor/proactive') {
    return {
      enabled: false, interval_minutes: null, decisions_24h: { total: 0, approved: 0, by_reason: {} },
      last_allow_ts: null, next_tick_eta: null, timeline: [],
    }
  }
  if (path === 'monitor/storage') {
    return {
      authority: { events: 'postgres', vectors: 'postgres', assets: 'filesystem' },
      postgres: {
        status: 'ok', version: 'PostgreSQL 16.4', pgvector: { installed: true, version: '0.8.0' },
      },
      projection: { status: 'ok', lag_events: 0, applied_seq: 0 },
      assets: {
        status: 'ok', files: 0, bytes: 0, by_category: {}, stale_incoming: 0, trash_files: 0,
        duplicate_asset_ids: [], invalid_names: [],
      },
    }
  }
  if (path === 'monitor/speech') {
    const empty = { count: 0, p50_first_ms: null, p90_first_ms: null, degraded_rate: null, by_mode: {} }
    return { window: 0, tts: empty, asr: empty }
  }
  if (path === 'monitor/tasks') return { total: 0, runs: [], source_present: false }
  throw new Error(`unexpected path ${path}`)
}

async function mountPage(next: Record<string, unknown> = {}): Promise<HTMLElement> {
  responses = next
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(SettingsMonitorPage)
  mounted.mount(host)
  for (let index = 0; index < 16; index += 1) await Promise.resolve()
  return host
}

function textOf(host: HTMLElement, testId: string): string {
  const node = host.querySelector(`[data-testid="${testId}"]`)
  if (!node) throw new Error(`missing ${testId}`)
  return node.textContent ?? ''
}

beforeEach(() => {
  refineStatus.value = null
  refineStatusError.value = ''
  mockedRequest.mockReset()
  mockedRequest.mockImplementation(((_method: string, path: string) =>
    Promise.resolve(path in responses ? responses[path] : defaults(path))) as never)
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
})

describe('后台监测页', () => {
  it('事件流统计按当前后端响应显示事件数、统计日数和类型分布', async () => {
    const host = await mountPage({
      'monitor/eventstream': {
        total: 12,
        total_bytes: 4096,
        day_count: 45,
        first_day: '2026-12-11',
        last_day: '2026-12-12',
        last_event_ts: '2026-12-12T21:00:00+08:00',
        by_type: { message: 9, soul_rewritten: 3 },
        days: [
          { date: '2026-12-11', count: 5, bytes: 1024, by_type: { message: 5 } },
          { date: '2026-12-12', count: 7, bytes: 3072, by_type: { message: 4, soul_rewritten: 3 } },
        ],
      },
    })

    expect(textOf(host, 'monitor-es-total')).toBe('12')
    const block = textOf(host, 'monitor-block-eventstream')
    // 统计日总数读 day_count（有事件的全部天数），与 days 数组里只返回最近几天是两回事
    expect(block, '有记录的天数应显示后端的 day_count').toContain('45 天有记录')
    expect(block, '按天分布应显示 days 数组里返回的天数').toContain('最近 2 天')
    expect(host.querySelector('[data-testid="monitor-es-types"]')).toBeNull()
  })

  it('投影状态显示事件流头、灵魂提炼位点与时间线快照', async () => {
    const host = await mountPage()

    const table = textOf(host, 'monitor-pj-table')
    expect(table).toContain('记录更新到')
    expect(table).toContain('灵魂提炼进度')
    expect(table).toContain('已处理到 2026-12-12，还有 2 条待处理')
    expect(table).toContain('聊天记录整理')
  })

  it('提炼健康度列出灵魂提炼、上下文压缩和定时任务', async () => {
    const host = await mountPage({
      'monitor/refine': {
        basis: 'event_stream',
        pipelines: { soul: busy, compressor: quiet, tasks: quiet },
      },
    })

    const table = textOf(host, 'monitor-rf-table')
    expect(table).toContain('灵魂提炼')
    expect(table).toContain('上下文压缩')
    expect(table).toContain('定时任务')
  })

  it('所有管道零产出时提炼健康度显示空态', async () => {
    const host = await mountPage({
      'monitor/refine': { pipelines: { soul: quiet, compressor: quiet, tasks: quiet } },
    })

    expect(host.querySelector('[data-testid="monitor-rf-empty"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="monitor-rf-table"]')).toBeNull()
  })

  it('提炼运行状态显示灵魂提炼的运行进度', async () => {
    const host = await mountPage({
      'monitor/refine/status': {
        updated_at: '2026-12-12T21:00:00+08:00',
        nightly_at: '03:33',
        pipelines: { soul: { ...idleRuntime, state: 'running', processed: 1, total: 3, pending: 2 } },
      },
    })

    const rows = host.querySelectorAll('[data-testid="monitor-refine-runtime"] tbody tr')
    expect(rows).toHaveLength(1)
    const table = textOf(host, 'monitor-refine-runtime')
    expect(table).toContain('灵魂提炼')
    expect(table).toContain('运行中')
    expect(table).toContain('1/3')
  })
})

// ── 原观测看板块（A7 并入设置 → 监测） ──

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

describe('设置 → 监测：定时任务最近运行', () => {
  it('加载中显示独立骨架，不发额外请求', async () => {
    const host = await mountPage({ 'monitor/tasks': new Promise(() => undefined) })

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'monitor/tasks')
    expect(host.querySelector('[data-testid="tasks-loading"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="tasks-empty"]')).toBeNull()
  })

  it('completed 运行展示触发时间、状态、模型/预算与结果引用', async () => {
    const host = await mountPage({ 'monitor/tasks': { total: 1, runs: [run()] } })

    expect(host.querySelector('[data-testid="task-run-row"]')).toBeTruthy()
    expect(host.textContent).toContain('已完成')
    expect(host.textContent).toContain('2026-11-24 07:59:59')
    expect(host.textContent).toContain('2/8')
    expect(host.textContent).toContain('fake-task')
    expect(host.textContent).not.toContain('evt_msg')
  })

  it('running 状态显示运行中', async () => {
    const host = await mountPage({
      'monitor/tasks': {
        total: 1,
        runs: [run({ state: 'running', result_ref: null, duration_ms: null })],
      },
    })

    expect(host.textContent).toContain('运行中')
    expect(textOf(host, 'tasks-section')).not.toContain('已完成')
  })

  it('skipped 状态显示已跳过与理由', async () => {
    const host = await mountPage({
      'monitor/tasks': {
        total: 1,
        runs: [run({ state: 'skipped', verdict: 'skip', reason: '今天已执行', result_ref: null })],
      },
    })

    expect(host.textContent).toContain('已跳过')
    expect(host.textContent).toContain('今天已执行')
  })

  it('degraded 状态显示降级', async () => {
    const host = await mountPage({
      'monitor/tasks': { total: 1, runs: [run({ state: 'degraded', verdict: 'degraded', result_ref: 'evt_deg' })] },
    })

    expect(host.textContent).toContain('降级')
    expect(host.textContent).not.toContain('evt_deg')
  })

  it('空数据展示独立空态', async () => {
    const host = await mountPage({ 'monitor/tasks': { total: 0, runs: [] } })

    expect(host.querySelector('[data-testid="tasks-empty"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="task-run-row"]')).toBeNull()
  })

  it('请求失败显示错误条且不伪造运行记录', async () => {
    const host = await mountPage({ 'monitor/tasks': Promise.reject(new Error('network down')) })

    expect(host.querySelector('[data-testid="error-banner"]')).toBeTruthy()
    expect(host.textContent).toContain('network down')
    expect(host.querySelector('[data-testid="task-run-row"]')).toBeNull()
  })
})

describe('模型调用花费展示', () => {
  it('分别显示人民币与美元估算、套餐调用与未定价提示', async () => {
    const stat = {
      calls: 2, errors: 0, error_rate: 0, avg_latency_ms: 120, out_chars: 40,
      tokens: 1700,
      usage: { input_tokens: 1000, output_tokens: 500, cache_read_tokens: 200, cache_write_tokens: 0 },
      costs: [{ currency: 'CNY', amount: 0.03384 }],
      plan_calls: 0, unpriced_calls: 0, no_usage_calls: 0,
    }
    const host = await mountPage({
      'monitor/llm?window=24h': {
        window: '24h', source_present: true,
        calls: 5, errors: 0, error_rate: 0, avg_latency_ms: 120, out_chars: 100, tokens: 3580,
        usage: { input_tokens: 2120, output_tokens: 1060, cache_read_tokens: 400, cache_write_tokens: 0 },
        costs: [{ currency: 'CNY', amount: 0.03384 }, { currency: 'USD', amount: 0.0002 }],
        plan_calls: 1, unpriced_calls: 1, no_usage_calls: 1,
        by_role: { chat: stat },
        by_model: { 'deepseek-v4-pro': stat },
        by_ref: {
          'deepseek/deepseek-v4-pro': stat,
          'kimi_code/glm-x': {
            ...stat, tokens: 15,
            costs: [], plan_calls: 1, unpriced_calls: 0, no_usage_calls: 0,
          },
        },
        latency_buckets: [],
        scan: { files: 1, lines: 5, malformed_lines: 0, truncated: false },
      },
    })

    const cost = textOf(host, 'monitor-llm-cost')
    expect(cost).toContain('¥0.0338')
    expect(cost).toContain('$0.000200')
    expect(cost).toContain('套餐调用 1 次')
    expect(cost).toContain('未定价 1 次')
    expect(cost).toContain('不是真实账单')

    const models = textOf(host, 'monitor-llm-models')
    expect(models).toContain('deepseek · deepseek-v4-pro')
    expect(models).toContain('¥0.0338')
    expect(models).toContain('套餐 1 次')
  })
})
