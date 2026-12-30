import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest, ApiError } from '../src/api/client'
import MemoryView from '../src/views/MemoryView.vue'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return {
    ...actual,
    apiRequest: vi.fn(),
    authHeaders: vi.fn(() => undefined),
    currentApiBase: vi.fn(() => '/'),
    joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
    noteUnauthorized: vi.fn(),
  }
})

const mockedRequest = vi.mocked(apiRequest)

const LIBRARIES = [
  {
    library_id: 'default', name: '默认知识库', type: 'text', status: 'active', ai_access: true,
    index: { state: 'ready', documents: 2, failed_documents: 1, chunks: 9, vectors: 8, missing_vectors: 1 },
  },
  {
    library_id: 'notes', name: '笔记', type: 'text', status: 'active', ai_access: false,
    index: { state: 'partial', documents: 3, failed_documents: 0, chunks: 7, vectors: 7, missing_vectors: 0 },
  },
  {
    library_id: 'diary', name: '日记', type: 'text', status: 'active', builtin: 'diary', ai_access: false,
    index: { state: 'ready', documents: 100, failed_documents: 0, chunks: 500, vectors: 500, missing_vectors: 0 },
  },
  {
    library_id: 'gallery', name: '图库', type: 'image', status: 'active', builtin: 'gallery', ai_access: false,
    index: { state: 'ready', documents: 40, failed_documents: 0, chunks: 40, vectors: 40, missing_vectors: 0 },
  },
]

const GALLERY_STORAGE = { items: 3, bytes: 4096, trash_items: 1, trash_bytes: 1024 }

/** 占用只看服务端全量口径：`limit=1` 拿 `total_bytes`，不遍历 documents 累加。 */
const USAGE = { documents: [], count: 0, total: 2, total_bytes: 2176, limit: 1, next_cursor: null }

type Overrides = Partial<Record<'recall' | 'libraries' | 'files' | 'usage' | 'gallery', unknown>>

/** 记忆页的数字卡后端假面：recall / libraries / files(limit=1) / gallery storage。 */
function mockBackend(overrides: Overrides = {}): void {
  mockedRequest.mockImplementation(async (method: string, path: string) => {
    if (path === 'recall/status') {
      if (overrides.recall instanceof Error) throw overrides.recall
      if (overrides.recall) return overrides.recall
      return {
        conversation_index: {
          messages: 42, chunks: 50, vectors: 50, missing_vectors: 2, pending_messages: true,
        },
      }
    }
    if (path === 'knowledge/libraries/gallery/storage') {
      if (overrides.gallery instanceof Error) throw overrides.gallery
      return overrides.gallery ?? GALLERY_STORAGE
    }
    if (path.startsWith('knowledge/libraries')) {
      if (overrides.libraries instanceof Error) throw overrides.libraries
      if (overrides.libraries) return overrides.libraries
      return { default_library_id: null, libraries: LIBRARIES, count: LIBRARIES.length }
    }
    if (path.startsWith('knowledge/files')) {
      if (overrides.usage instanceof Error) throw overrides.usage
      return overrides.usage ?? USAGE
    }
    if (method === 'DELETE') return { deleted: 'ok', status: 'ok' }
    return {}
  })
}

function mountPage(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(MemoryView).mount(host)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

function statValue(host: HTMLElement, testid: string): string {
  return host.querySelector(`[data-testid="${testid}"]`)?.textContent?.trim() || ''
}

beforeEach(() => {
  mockedRequest.mockReset()
  mockBackend()
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('记忆页数字卡', () => {
  it('用真实数据渲染五张卡（对话原文/知识文档/片段向量/待补失败/存储占用）', async () => {
    const host = mountPage()
    await flush()

    expect(host.querySelectorAll('[data-testid="memory-overview"] .stat-card')).toHaveLength(5)
    // 对话原文：messages=42（不是切块数）
    expect(statValue(host, 'conversation-index-stats')).toContain('42')
    // 知识文档：只汇总普通库 2+3，不含日记 100 与图库 40；标明是「已入库」口径
    expect(statValue(host, 'stat-documents')).toContain('5')
    expect(statValue(host, 'stat-documents')).not.toContain('105')
    expect(statValue(host, 'stat-documents')).toContain('知识资料')
    expect(statValue(host, 'stat-documents')).toContain('只统计已经整理好的资料')
    // 片段/向量：9+7 / 8+7
    expect(statValue(host, 'stat-chunks')).toContain('16')
    expect(statValue(host, 'stat-chunks')).toContain('15')
    // 待补/失败：missing 1 / failed 1
    expect(statValue(host, 'stat-pending')).toContain('1')
    // 存储：知识资料 128+2048=2176 B（2.1 KB）+ 图库 4096+1024=5120 B（5.0 KB）
    expect(statValue(host, 'stat-storage-value')).toBe('7.1 KB')
    expect(host.textContent).toContain('有新消息待处理')
    // 占用只读服务端全量口径：发 limit=1 取 total_bytes，不拉全量 documents。
    expect(mockedRequest.mock.calls.some((call) => String(call[1]) === 'knowledge/files?limit=1'))
      .toBe(true)
  })

  it('conversation_index 键缺席时显示「状态不可用」，不展示 0', async () => {
    mockBackend({ recall: {} })
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="conversation-index-unavailable"]')).not.toBeNull()
    expect(host.textContent).toContain('状态不可用')
    expect(host.querySelector('[data-testid="conversation-index-stats"]')).toBeNull()
  })

  it('字段缺失时对应数字卡显示「状态不可用」，其余照常', async () => {
    mockBackend({
      recall: { conversation_index: { chunks: 10, vectors: 10 } },
      libraries: { libraries: [{ library_id: 'default', name: '默认知识库', type: 'text' }] },
    })
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="conversation-index-unavailable"]')).not.toBeNull()
    // 库清单存在但 index 键缺席：知识类数字卡按不可用降级，不写 0
    expect(host.querySelector('[data-testid="stat-documents"]')?.textContent).toContain('状态不可用')
    expect(host.querySelector('[data-testid="stat-documents"]')?.textContent).not.toContain('0 件')
  })

  it('部分来源失败：给出部分失败提示，其余数字照常显示', async () => {
    mockBackend({ gallery: new ApiError('http', 503, '图库占用读取失败') })
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="memory-partial-failure"]')?.textContent)
      .toContain('图库占用')
    // 知识资料仍可统计，图库部分标为不可用
    expect(statValue(host, 'stat-storage-value')).toBe('2.1 KB')
    expect(host.querySelector('[data-testid="stat-storage"]')?.textContent).toContain('图库不可用')
  })

  it('全部来源失败：显示可重试的失败态，不伪造数字', async () => {
    const failure = new Error('后端不可达')
    mockBackend({
      recall: failure, libraries: failure, usage: failure, gallery: failure,
    })
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="memory-load-failure"]')?.textContent)
      .toContain('暂时读不到记忆状态')
    expect(host.querySelectorAll('[data-testid="memory-overview"] .stat-unavailable')).toHaveLength(5)
  })

  it('占用读取失败只影响存储卡，图库占用照常显示', async () => {
    mockBackend({ usage: new ApiError('http', 503, '知识资料读取失败') })
    const host = mountPage()
    await flush()

    // 图库仍在：只把知识资料部分标为不可用，总占用不伪造知识部分。
    expect(statValue(host, 'stat-storage-value')).toBe('5.0 KB')
    expect(host.querySelector('[data-testid="stat-storage"]')?.textContent).toContain('知识资料不可用')
    expect(host.textContent).toContain('知识资料占用')
  })

  it('服务端没给 total_bytes 时存储卡按不可用降级，不用已加载条数冒充', async () => {
    mockBackend({ usage: { documents: [], count: 0, total: 3 } })
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="stat-storage"]')?.textContent).toContain('知识资料不可用')
    // 只剩图库占用；知识部分不拿 documents 的 size 累加冒充。
    expect(statValue(host, 'stat-storage-value')).toBe('5.0 KB')
    expect(host.textContent).toContain('知识资料占用')
  })

  it('记忆页只保留只读数字卡：不再挂资料表、知识库管理卡、授权卡与最近删除', async () => {
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="knowledge-files-table"]')).toBeNull()
    expect(host.querySelector('[data-testid="knowledge-libraries-card"]')).toBeNull()
    expect(host.querySelector('[data-testid="knowledge-access-card"]')).toBeNull()
    expect(host.querySelector('[data-testid="knowledge-trash-card"]')).toBeNull()
    expect(mockedRequest.mock.calls.some((call) => String(call[1]).startsWith('knowledge/trash')))
      .toBe(false)
  })

  it('刷新按钮会重新请求全部来源', async () => {
    const host = mountPage()
    await flush()
    const before = mockedRequest.mock.calls.length

    const refresh = host.querySelector('[data-testid="memory-refresh"]') as HTMLButtonElement
    refresh.click()
    await flush()

    expect(mockedRequest.mock.calls.length).toBeGreaterThan(before)
  })
})
