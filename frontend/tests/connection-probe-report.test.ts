/**
 * 设置页「测试连接」的报告：成功要说明依据，失败要带原因（HTTP 状态 / 服务端说明）。
 * 只用 jsdom localStorage + mock fetch，不访问真实网络。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  PROBE_TIMEOUT_MS,
  __resetConnectionProfilesForTests,
  connectionState,
  probeConnection,
  probeProfile,
} from '../src/stores/connection'

const PROFILE = {
  id: 'prf_probe',
  name: '本机',
  base_url: 'http://assistant.test',
  server_id: 'srv_1',
  last_used: '2026-12-19T00:00:00Z',
  credential_ref: 'keyring://my-ai-assistant.connection/prf_probe',
}

function seed(): void {
  localStorage.setItem('assistant.connectionProfiles', JSON.stringify([PROFILE]))
  localStorage.setItem('assistant.activeProfileId', PROFILE.id)
}

function response(status: number, body: string): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => body,
  } as unknown as Response
}

beforeEach(() => {
  __resetConnectionProfilesForTests()
  localStorage.clear()
  seed()
})

afterEach(() => {
  vi.unstubAllGlobals()
  __resetConnectionProfilesForTests()
})

describe('probeProfile 报告', () => {
  it('成功时返回 connected 与 HTTP 状态', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(200, '{}')))

    const report = await probeProfile(PROFILE.id)

    expect(report.result).toBe('connected')
    expect(report.status).toBe(200)
  })

  it('401 时返回 auth-failed 并带服务端说明', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(401, '{"detail":"令牌无效"}')))

    const report = await probeProfile(PROFILE.id)

    expect(report.result).toBe('auth-failed')
    expect(report.status).toBe(401)
    expect(report.reason).toBe('令牌无效')
  })

  it('5xx 时返回 unreachable 并带 HTTP 状态与服务端错误码', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(503, '{"error":"数据库不可用"}')))

    const report = await probeProfile(PROFILE.id)

    expect(report.result).toBe('unreachable')
    expect(report.status).toBe(503)
    expect(report.reason).toBe('数据库不可用')
    // 后端自身的 5xx 不按代理层上游不可达处理
    expect(report.upstreamUnreachable).toBeFalsy()
  })

  it('代理返回 500 且响应体为空时识别为上游不可达（Vite 实测行为）', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(500, '')))

    const report = await probeProfile(PROFILE.id)

    expect(report.result).toBe('unreachable')
    expect(report.status).toBe(500)
    expect(report.upstreamUnreachable).toBe(true)
    expect(report.reason).toBeUndefined()
  })

  it('代理返回 500 且响应体是非 JSON 文本时识别为上游不可达', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(
      500,
      'Error occurred while trying to proxy: assistant.test/config',
    )))

    const report = await probeProfile(PROFILE.id)

    expect(report.result).toBe('unreachable')
    expect(report.status).toBe(500)
    expect(report.upstreamUnreachable).toBe(true)
    expect(report.reason).toContain('proxy')
  })

  it('后端 500 返回 JSON 但没有 detail 时仍按后端错误处理', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(500, '{}')))

    const report = await probeProfile(PROFILE.id)

    expect(report.result).toBe('unreachable')
    expect(report.status).toBe(500)
    expect(report.upstreamUnreachable).toBeFalsy()
  })

  it('网关 502 且无服务端说明时识别为上游不可达', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response(502, '')))

    const report = await probeProfile(PROFILE.id)

    expect(report.result).toBe('unreachable')
    expect(report.upstreamUnreachable).toBe(true)
  })

  it('网络错误时返回 unreachable 并说明是网络错误', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new Error('Failed to fetch')
    }))

    const report = await probeProfile(PROFILE.id)

    expect(report.result).toBe('unreachable')
    expect(report.status).toBeUndefined()
    expect(report.reason).toContain('网络错误')
  })

  it('档案不存在时给出可读原因，不发请求', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    const report = await probeProfile('prf_missing')

    expect(report.result).toBe('unreachable')
    expect(report.reason).toContain('连接档案不存在')
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('后端一直不响应时按超时失败，不无限等待', async () => {
    vi.useFakeTimers()
    try {
      vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})))
      const pending = probeProfile(PROFILE.id)
      await vi.advanceTimersByTimeAsync(PROBE_TIMEOUT_MS)
      const report = await pending

      expect(report.result).toBe('unreachable')
      expect(report.reason).toContain('超时')
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('顶栏连接探活超时', () => {
  it('后端无响应时从「检测中」切到「断开」', async () => {
    vi.useFakeTimers()
    try {
      vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})))
      const pending = probeConnection()
      await vi.advanceTimersByTimeAsync(0)
      expect(connectionState.value).toBe('checking')

      await vi.advanceTimersByTimeAsync(PROBE_TIMEOUT_MS)
      await expect(pending).resolves.toBe('unreachable')
      expect(connectionState.value).toBe('unreachable')
    } finally {
      vi.useRealTimers()
    }
  })
})
