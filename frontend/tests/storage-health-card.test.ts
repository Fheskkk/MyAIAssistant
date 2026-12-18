import { createApp } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import StorageHealthCard from '../src/views/settings/StorageHealthCard.vue'

vi.mock('../src/api/client', () => ({ apiRequest: vi.fn() }))

const mockedRequest = vi.mocked(apiRequest)

function mountCard(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(StorageHealthCard).mount(host)
  return host
}

async function flush(): Promise<void> {
  await Promise.resolve()
  await Promise.resolve()
  await Promise.resolve()
}

beforeEach(() => {
  mockedRequest.mockReset()
})

describe('StorageHealthCard', () => {
  it('展示 PostgreSQL、pgvector、本地资产目录与当前权威后端', async () => {
    mockedRequest.mockResolvedValue({
      authority: { events: 'postgres', vectors: 'postgres', assets: 'filesystem' },
      postgres: {
        status: 'ok',
        version: 'PostgreSQL 16.4',
        pgvector: { installed: true, version: '0.8.0' },
      },
      assets: { status: 'ok', files: 12, bytes: 1048576 },
    })

    const host = mountCard()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'monitor/storage')
    expect(host.textContent).toContain('PostgreSQL 16.4')
    expect(host.textContent).toContain('pgvector 0.8.0')
    expect(host.textContent).toContain('本地资产目录')
    expect(host.textContent).toContain('12 个文件')
    expect(host.textContent).toContain('PostgreSQL / pgvector / 本地文件')
  })

  it('区分投影滞后与异常资产 ID，不显示为健康', async () => {
    mockedRequest.mockResolvedValue({
      authority: { events: 'postgres', vectors: 'postgres', assets: 'filesystem' },
      postgres: { status: 'ok', version: 'PostgreSQL 16.4', pgvector: { installed: true, version: '0.8.0' } },
      projection: { status: 'lagging', lag_events: 3 },
      assets: {
        status: 'missing',
        files: 2,
        duplicate_asset_ids: ['ast_missing'],
      },
    })

    const host = mountCard()
    await flush()

    expect(host.textContent).toContain('投影滞后')
    expect(host.textContent).toContain('落后 3 个事件')
    expect(host.textContent).toContain('本地资产目录')
    expect(host.textContent).toContain('重复资产 ID：ast_missing')
  })

  it('单个服务异常时如实展示，不伪造健康', async () => {
    mockedRequest.mockResolvedValue({
      authority: { events: 'postgres', vectors: 'postgres', assets: 'filesystem' },
      postgres: { status: 'error', error: 'health_check_failed' },
      assets: { status: 'ok', files: 0, bytes: 0 },
    })

    const host = mountCard()
    await flush()

    expect(host.textContent).toContain('PostgreSQL')
    expect(host.textContent).toContain('异常')
    expect(host.textContent).not.toContain('全部健康')
  })
})
