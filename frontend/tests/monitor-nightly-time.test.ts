/**
 * 设置「运行监控 → 提炼进度」里的夜间整理时刻：回显 / 脏检查 / 保存走
 * PUT /config/maintenance 并同步 refineStatus.nightly_at / 失败提示 / 桥缺席降级。
 */
import { createApp, type App } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import { refineStatus, refineStatusError } from '../src/stores/refineStatus'
import SettingsMonitorPage from '../src/views/settings/SettingsMonitorPage.vue'

vi.mock('../src/api/client', () => ({ apiRequest: vi.fn() }))

const mockedRequest = vi.mocked(apiRequest)

const idleRuntime = {
  state: 'idle', processed: 0, total: null, pending: 0,
  started_at: null, finished_at: null, message: null, error: null,
}

function defaults(path: string): unknown {
  if (path === 'monitor/eventstream') {
    return { total: 0, total_bytes: 0, day_count: 0, first_day: null, last_day: null,
      last_event_ts: null, by_type: {}, days: [] }
  }
  if (path === 'monitor/projections') {
    return {
      head: { date: '2026-12-12', line: 7 },
      soul_cursor: { events: { date: '2026-12-12', line: 5, lag_events: 2 } },
      snapshot: { present: false, last_applied: null, tail_ts: null, mtime: null },
      folded_sessions_count: null,
      intention: { open: 0, done: 0, cancelled: 0, watermark_event_id: null, watermark_ts: null, materialized_at: null },
      throttle: { fires_total: 0, last_fire_per_topic: [] },
    }
  }
  if (path === 'monitor/refine') return { pipelines: {} }
  if (path === 'monitor/refine/status') {
    return { updated_at: null, nightly_at: '03:33', pipelines: { soul: idleRuntime } }
  }
  if (path === 'monitor/storage') {
    return { authority: { events: 'postgres', vectors: 'postgres', assets: 'filesystem' },
      postgres: { status: 'ok', version: 'PostgreSQL 16.4', pgvector: { installed: true, version: '0.8.0' } },
      projection: { status: 'ok', lag_events: 0, applied_seq: 0 },
      assets: { status: 'ok', files: 0, bytes: 0, by_category: {}, stale_incoming: 0, trash_files: 0,
        duplicate_asset_ids: [], invalid_names: [] } }
  }
  if (path === 'monitor/speech') {
    const empty = { count: 0, p50_first_ms: null, p90_first_ms: null, degraded_rate: null, by_mode: {} }
    return { window: 0, tts: empty, asr: empty }
  }
  if (path === 'monitor/tasks') return { total: 0, runs: [], source_present: false }
  if (path.startsWith('monitor/llm')) {
    return { window: '24h', total: 0, calls: 0, errors: 0, error_rate: 0, avg_latency_ms: null,
      out_chars: 0, tokens: null, source_present: false, by_role: {}, by_model: {},
      latency_buckets: [], scan: { files: 0, lines: 0, malformed_lines: 0, truncated: false } }
  }
  if (path === 'monitor/proactive') {
    return { enabled: false, interval_minutes: null, decisions_24h: { total: 0, approved: 0, by_reason: {} },
      last_allow_ts: null, next_tick_eta: null, timeline: [] }
  }
  if (path === 'config/maintenance') return { maintenance: { nightly_time: '03:33' } }
  throw new Error(`unexpected path ${path}`)
}

let overrides: Record<string, unknown> = {}
let mounted: App | null = null

async function mountPage(next: Record<string, unknown> = {}): Promise<HTMLElement> {
  overrides = next
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(SettingsMonitorPage)
  mounted.mount(host)
  for (let index = 0; index < 16; index += 1) await Promise.resolve()
  return host
}

function node<T extends HTMLElement>(host: HTMLElement, testId: string): T {
  const found = host.querySelector(`[data-testid="${testId}"]`)
  if (!found) throw new Error(`missing ${testId}`)
  return found as T
}

async function settle(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

function setInput(host: HTMLElement, value: string): void {
  const input = node<HTMLInputElement>(host, 'nightly-time-input')
  input.value = value
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

beforeEach(() => {
  refineStatus.value = null
  refineStatusError.value = ''
  mockedRequest.mockReset()
  mockedRequest.mockImplementation(((method: string, path: string, body?: unknown) => {
    if (method === 'PUT' && path === 'config/maintenance') {
      return Promise.resolve({ nightly_time: (body as { nightly_time: string }).nightly_time, status: 'ok' })
    }
    return Promise.resolve(path in overrides ? overrides[path] : defaults(path))
  }) as never)
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
})

describe('夜间整理时刻设置', () => {
  it('回显服务端值；未改动时保存钮禁用', async () => {
    const host = await mountPage()
    expect(node<HTMLInputElement>(host, 'nightly-time-input').value).toBe('03:33')
    expect(node<HTMLButtonElement>(host, 'nightly-time-save').disabled).toBe(true)
    expect(host.querySelector('[data-testid="nightly-time-notice"]')).toBeNull()
    expect(mockedRequest).toHaveBeenCalledWith('GET', 'config/maintenance')
  })

  it('改动后保存：PUT 成功 → 提示 + 同步 refineStatus.nightly_at', async () => {
    const host = await mountPage()
    setInput(host, '04:00')
    await settle()
    const button = node<HTMLButtonElement>(host, 'nightly-time-save')
    expect(button.disabled).toBe(false)
    button.click()
    await settle()
    const put = mockedRequest.mock.calls.find((call) => call[1] === 'config/maintenance' && call[0] === 'PUT')
    expect(put?.[2]).toEqual({ nightly_time: '04:00' })
    expect(node(host, 'nightly-time-notice').textContent).toContain('已改为 04:00')
    expect(node<HTMLInputElement>(host, 'nightly-time-input').value).toBe('04:00')
    expect(refineStatus.value?.nightly_at).toBe('04:00')
    expect(node<HTMLButtonElement>(host, 'nightly-time-save').disabled).toBe(true)
  })

  it('服务端拒绝（400）→ 失败提示，保留草稿，不同步展示值', async () => {
    const host = await mountPage()
    const calls = mockedRequest.mock.calls.length
    mockedRequest.mockImplementation(((method: string, path: string) => {
      if (method === 'PUT' && path === 'config/maintenance') {
        return Promise.reject(new Error('夜间整理时间必须是 HH:MM（24 小时制）'))
      }
      return Promise.resolve(path in overrides ? overrides[path] : defaults(path))
    }) as never)
    setInput(host, '22:45')
    await settle()
    node<HTMLButtonElement>(host, 'nightly-time-save').click()
    await settle()
    expect(mockedRequest.mock.calls.length).toBeGreaterThan(calls)
    expect(node(host, 'nightly-time-notice').textContent).toContain('保存失败')
    expect(refineStatus.value?.nightly_at).toBe('03:33')
  })

  it('管理桥缺席（503）→ 读取失败提示，输入留空、保存不可用', async () => {
    const host = await mountPage({ 'config/maintenance': Promise.reject(new Error('该功能暂不可用')) })
    expect(node(host, 'nightly-time-notice').textContent).toContain('读取失败')
    expect(node<HTMLInputElement>(host, 'nightly-time-input').value).toBe('')
    expect(node<HTMLButtonElement>(host, 'nightly-time-save').disabled).toBe(true)
  })
})
