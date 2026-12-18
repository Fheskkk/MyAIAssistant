import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import { playbackMetrics } from '../src/stores/voice'
import SettingsMonitorPage from '../src/views/settings/SettingsMonitorPage.vue'

vi.mock('../src/api/client', () => ({ apiRequest: vi.fn() }))

const mockedRequest = vi.mocked(apiRequest)

function response(path: string): unknown {
  if (path === 'monitor/eventstream') {
    return { total: 0, total_bytes: 0, day_count: 0, first_day: null, last_day: null,
      last_event_ts: null, by_type: {}, days: [] }
  }
  if (path === 'monitor/projections') {
    return { head: null, soul_cursor: { events: null },
      snapshot: { present: false, last_applied: null, tail_ts: null, mtime: null },
      folded_sessions_count: null,
      intention: { open: null, done: null, cancelled: null, watermark_event_id: null,
        watermark_ts: null, materialized_at: null },
      throttle: { fires_total: 0, last_fire_per_topic: [] } }
  }
  if (path === 'monitor/refine') return { pipelines: {} }
  if (path.startsWith('monitor/llm')) {
    return { window: '24h', total: 0, calls: 0, errors: 0, error_rate: 0, avg_latency_ms: null,
      out_chars: 0, tokens: null, source_present: false, by_role: {}, by_model: {},
      latency_buckets: [], scan: { files: 0, lines: 0, malformed_lines: 0, truncated: false } }
  }
  if (path === 'monitor/proactive') {
    return { enabled: false, interval_minutes: null,
      decisions_24h: { total: 0, approved: 0, by_reason: {} },
      last_allow_ts: null, next_tick_eta: null, timeline: [] }
  }
  if (path === 'monitor/storage') {
    return { authority: { events: 'postgres', vectors: 'postgres', assets: 'filesystem' },
      postgres: { status: 'ok', version: 'PostgreSQL 16.4',
        pgvector: { installed: true, version: '0.8.0' } },
      projection: { status: 'ok', lag_events: 0, applied_seq: 0 },
      assets: { status: 'ok', files: 0, bytes: 0, by_category: {}, stale_incoming: 0,
        trash_files: 0, duplicate_asset_ids: [], invalid_names: [] } }
  }
  if (path === 'monitor/speech') {
    return {
      window: 200,
      tts: { count: 2, p50_first_ms: 120, p90_first_ms: 300, degraded_rate: 0, by_mode: { stream: 2 } },
      asr: { count: 0, p50_first_ms: null, p90_first_ms: null, degraded_rate: null, by_mode: {} },
      persistence: { count: 2, ok: 2, failed: 0, p50_ms: 8, p90_ms: 12 },
      playback: {
        count: 2,
        first_audio: { p50_ms: 420, p95_ms: 480 },
        gaps: { p50_ms: 0, p95_ms: 300 },
        prefetch_lag: { p50_ms: -120, p95_ms: 300 },
        underruns: 1,
        underrun_rate: 0.5,
        sequence_ok: true,
      },
      cancel: {
        count: 2,
        cancel_ms: { p50_ms: 12, p95_ms: 30 },
        late_audio_dropped: 3,
        endpoint_early_truncated: 4,
        last_generation: 5,
      },
    }
  }
  if (path === 'monitor/tasks') return { total: 0, runs: [], source_present: false }
  throw new Error(`unexpected path ${path}`)
}

async function flush(): Promise<void> {
  for (let index = 0; index < 16; index += 1) await Promise.resolve()
}

beforeEach(() => {
  mockedRequest.mockReset()
  mockedRequest.mockImplementation(((method: string, path: string) => {
    void method
    return Promise.resolve(response(path))
  }) as never)
  playbackMetrics.value = {
    chunks: 3,
    sentences: 2,
    underruns: 1,
    firstAudioMs: 30,
    lastGapMs: 120,
  }
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('SettingsMonitorPage 语音播放指标', () => {
  it('展示后端首音 p50/p95、句间空隙、预取滞后与 underrun', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    createApp(SettingsMonitorPage).mount(host)
    await flush()

    const playback = host.querySelector('[data-testid="monitor-speech-playback"]')
    expect(playback).toBeTruthy()
    expect(playback?.textContent).toContain('420')
    expect(playback?.textContent).toContain('480')
    expect(playback?.textContent).toContain('句间空隙 p50 0')
    expect(playback?.textContent).toContain('预取滞后 p50 -120')
    expect(playback?.textContent).toContain('50.0%')
  })

  it('展示本机播放队列 underrun 与首音/空隙（不含正文）', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    createApp(SettingsMonitorPage).mount(host)
    await flush()

    const local = host.querySelector('[data-testid="monitor-speech-local"]')
    expect(local).toBeTruthy()
    expect(local?.textContent).toContain('30')
    expect(local?.textContent).toContain('120')
    expect(local?.textContent).toContain('1 / 2')
  })

  it('展示插话取消耗时、取消后迟到音频与端点过早截断', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    createApp(SettingsMonitorPage).mount(host)
    await flush()

    const cancel = host.querySelector('[data-testid="monitor-speech-cancel"]')
    expect(cancel).toBeTruthy()
    expect(cancel?.textContent).toContain('插话取消')
    expect(cancel?.textContent).toContain('12')
    expect(cancel?.textContent).toContain('30')
    expect(cancel?.textContent).toContain('迟到音频 3 块')
    expect(cancel?.textContent).toContain('端点过早截断 4 句')
    expect(cancel?.textContent).toContain('最近代次 5')
  })
})
