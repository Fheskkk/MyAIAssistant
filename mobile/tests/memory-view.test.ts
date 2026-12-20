// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 安卓记忆页：数字卡来自真实接口形状；接口失败/字段缺失 = 状态不可用；
 * 知识资料按服务端键集游标分页（next_cursor 累积、total/total_bytes 全量口径、
 * 按库筛选走 library_id、末页停止、刷新回到第一页）；日记与图库不混进资料列表。
 */

const api = vi.hoisted(() => ({ apiRequest: vi.fn() }))

vi.mock('../src/api/client', () => ({
  apiRequest: api.apiRequest,
  ApiError: class ApiError extends Error {},
}))

import MemoryView from '../src/views/MemoryView.vue'

const RECALL = {
  conversation_index: { messages: 128, chunks: 300, vectors: 296, pending_messages: true },
}
const LIBRARIES = {
  libraries: [
    { library_id: 'default', name: '默认知识库', index: { documents: 2, failed_documents: 1, chunks: 20, vectors: 18, missing_vectors: 2 } },
    { library_id: 'proj', name: '项目资料', index: { documents: 1, failed_documents: 0, chunks: 8, vectors: 8, missing_vectors: 0 } },
    { library_id: 'diary', name: '日记', index: { documents: 9, chunks: 9, vectors: 9 } },
    { library_id: 'gallery', name: '图库', index: { documents: 7, chunks: 7, vectors: 7 } },
  ],
}

interface FakeDoc {
  doc_id: string
  filename: string
  library_id: string
  size: number
  status: string
  updated_at?: string
}

const PAGE_SIZE = 50
const DOC_SIZE = 1024
let serverDocs: FakeDoc[] = []
let requests: string[] = []

function makeDoc(index: number, library = 'default'): FakeDoc {
  const prefix = library === 'proj' ? '项目' : '默认'
  return {
    doc_id: `${library}-${String(index).padStart(3, '0')}`,
    filename: `${prefix}-${String(index).padStart(3, '0')}.md`,
    library_id: library,
    size: DOC_SIZE,
    status: 'ready',
    updated_at: '2026-12-01T10:00:00+08:00',
  }
}

function seedDocs(): void {
  serverDocs = [
    ...Array.from({ length: 60 }, (_, index) => makeDoc(index + 1)),
    ...Array.from({ length: 60 }, (_, index) => makeDoc(index + 1, 'proj')),
  ]
  serverDocs[1].status = 'failed'
  serverDocs[1].filename = '坏文件.md'
}

/** 假服务端：只实现本页用到的三个端点 + 键集游标（stub 用下标当游标）。 */
async function fakeApi(_method: string, path: string): Promise<unknown> {
  requests.push(path)
  if (path.startsWith('recall/status')) return RECALL
  if (path.startsWith('knowledge/libraries')) return LIBRARIES
  if (!path.startsWith('knowledge/files')) throw new Error(`unexpected path ${path}`)

  const params = new URLSearchParams(path.includes('?') ? path.slice(path.indexOf('?') + 1) : '')
  let rows = serverDocs.slice()
  const libraryId = params.get('library_id')
  if (libraryId) rows = rows.filter((doc) => doc.library_id === libraryId)
  const status = params.get('status')
  if (status) rows = rows.filter((doc) => doc.status === status)
  const limit = Number(params.get('limit') || String(PAGE_SIZE))
  const start = Number(params.get('cursor') || '0')
  const page = rows.slice(start, start + limit)
  return {
    documents: page,
    count: page.length,
    total: rows.length,
    total_bytes: rows.reduce((sum, doc) => sum + doc.size, 0),
    limit,
    next_cursor: start + limit < rows.length ? String(start + limit) : null,
  }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await nextTick()
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(MemoryView).mount(host)
  return host
}

function fileNames(host: HTMLElement): string[] {
  return [...host.querySelectorAll('[data-testid="memory-file-item"] .file-name')]
    .map((item) => item.textContent?.trim() ?? '')
}

function fileRequests(): string[] {
  return requests.filter((path) => path.startsWith('knowledge/files'))
}

function moreButton(host: HTMLElement): HTMLElement | null {
  return host.querySelector('[data-testid="memory-files-more"]')
}

beforeEach(() => {
  document.body.innerHTML = ''
  seedDocs()
  requests = []
  api.apiRequest.mockReset()
  api.apiRequest.mockImplementation(fakeApi)
})

describe('MemoryView 数字卡', () => {
  it('按真实数据汇总，排除日记与图库，并给出可解释口径', async () => {
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="memory-stat-messages"]')?.textContent).toContain('128')
    // 只算 default + proj 的已入库文档（2 + 1）
    const docs = host.querySelector('[data-testid="memory-stat-documents"]')?.textContent ?? ''
    expect(docs).toContain('3')
    expect(docs).toContain('已入库')
    expect(host.querySelector('[data-testid="memory-stat-pending"]')?.textContent).toContain('2')
    // 存储占用读服务端 total_bytes（120 × 1 KB = 120.0 KB），不遍历已加载条目
    expect(host.querySelector('[data-testid="memory-stat-storage"]')?.textContent).toContain('120.0 KB')
  })

  it('占用用 ?limit=1 读 total_bytes，不发出全量拉取请求', async () => {
    mount()
    await flush()

    expect(fileRequests()).toContain('knowledge/files?limit=1')
    expect(fileRequests().some((path) => path === 'knowledge/files')).toBe(false)
    for (const path of fileRequests()) {
      expect(path).toMatch(/[?&]limit=/)
    }
  })
})

describe('MemoryView 知识资料分页', () => {
  it('首页用 total 显示总数、按 status=failed 的 total 显示失败件数', async () => {
    const host = mount()
    await flush()

    expect(fileNames(host)).toHaveLength(PAGE_SIZE)
    const count = host.querySelector('[data-testid="memory-files-count"]')?.textContent ?? ''
    expect(count).toContain('共 120 条')
    expect(count).toContain('已加载 50 条')
    expect(host.querySelector('[data-testid="memory-files-failed"]')?.textContent)
      .toContain('有 1 件')
    expect(fileRequests().some((path) => path.includes('status=failed'))).toBe(true)
  })

  it('翻页用 next_cursor 累积，末页停止且不再请求', async () => {
    const host = mount()
    await flush()

    moreButton(host)?.click()
    await flush()
    expect(fileNames(host)).toHaveLength(100)
    expect(fileRequests().some((path) => path.includes('cursor=50'))).toBe(true)
    expect(moreButton(host)).not.toBeNull()

    const before = fileRequests().length
    moreButton(host)?.click()
    await flush()
    expect(fileNames(host)).toHaveLength(120)
    expect(fileRequests().some((path) => path.includes('cursor=100'))).toBe(true)
    expect(moreButton(host)).toBeNull()
    const count = host.querySelector('[data-testid="memory-files-count"]')?.textContent ?? ''
    expect(count).toContain('共 120 条')
    expect(count).not.toContain('已加载')

    // 末页后不再发列表请求
    const settled = fileRequests().length
    expect(settled).toBe(before + 1)
  })

  it('按库筛选传 library_id 给服务端，不对已加载页本地过滤', async () => {
    const host = mount()
    await flush()
    // 第一页（50 条）没有项目库资料，本地过滤不可能得到项目资料
    expect(fileNames(host).some((name) => name.startsWith('项目'))).toBe(false)

    ;(host.querySelector('[data-testid="memory-filter-proj"]') as HTMLElement).click()
    await flush()

    const listPage = fileRequests()
      .filter((path) => path.includes('library_id=proj'))
      .find((path) => path.includes('limit=50')) ?? ''
    expect(listPage).not.toBe('')
    expect(listPage).not.toContain('cursor=')
    expect(fileNames(host)).toHaveLength(PAGE_SIZE)
    expect(fileNames(host).every((name) => name.startsWith('项目'))).toBe(true)
    expect(host.querySelector('[data-testid="memory-files-count"]')?.textContent)
      .toContain('共 60 条')
    // 项目库没有失败资料：失败提示不出现
    expect(host.querySelector('[data-testid="memory-files-failed"]')).toBeNull()
  })

  it('删除后刷新回到第一页，不残留已累积的旧页', async () => {
    const host = mount()
    await flush()
    moreButton(host)?.click()
    await flush()
    expect(fileNames(host)).toHaveLength(100)

    // 模拟他处删除两件资料（含已加载页里的条目）
    serverDocs = serverDocs.filter(
      (doc) => doc.doc_id !== 'default-001' && doc.doc_id !== 'default-002')
    requests = []
    ;(host.querySelector('[data-testid="memory-refresh"]') as HTMLElement).click()
    await flush()

    const first = fileRequests().find((path) => !path.includes('limit=1')) ?? ''
    expect(first).toContain('limit=50')
    expect(first).not.toContain('cursor=')
    expect(fileNames(host)).toHaveLength(PAGE_SIZE)
    expect(host.querySelector('[data-testid="memory-files-count"]')?.textContent)
      .toContain('共 118 条')
    expect(host.querySelector('[data-testid="memory-stat-storage"]')?.textContent)
      .toContain('118.0 KB')
  })
})

describe('MemoryView 图库/日记入口与失败降级', () => {
  it('图库入口可点，日记入口说明手机端暂不提供编辑', async () => {
    const host = mount()
    await flush()
    const diary = host.querySelector('[data-testid="memory-diary-entry"]')?.textContent ?? ''
    expect(diary).toContain('手机端暂不提供日记编辑')
    expect(host.querySelector('[data-testid="memory-diary-entry"]')?.tagName).toBe('DIV')
    expect(host.querySelector('[data-testid="memory-gallery-entry"]')?.tagName).toBe('BUTTON')
  })

  it('接口失败显示状态不可用与可重试提示，不用 0 冒充', async () => {
    api.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('recall/status')) throw new Error('network')
      if (path.startsWith('knowledge/libraries')) return LIBRARIES
      if (path.startsWith('knowledge/files')) throw new Error('network')
      return {}
    })
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="memory-partial-failure"]')?.textContent)
      .toContain('对话原文索引')
    expect(host.querySelector('[data-testid="memory-stat-messages"]')?.textContent)
      .toContain('状态不可用')
    expect(host.querySelector('[data-testid="memory-files-unavailable"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="memory-stat-storage"]')?.textContent)
      .toContain('状态不可用')
    // 成功的知识库统计仍显示，不因部分失败整页清空
    expect(host.querySelector('[data-testid="memory-stat-documents"]')?.textContent).toContain('3')
  })

  it('全部失败时给整页失败态，不显示假数字', async () => {
    api.apiRequest.mockRejectedValue(new Error('down'))
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="memory-load-failure"]')).not.toBeNull()
    const text = host.textContent ?? ''
    expect(text).toContain('状态不可用')
    expect(host.querySelector('[data-testid="memory-file-item"]')).toBeNull()
  })

  it('旧服务端缺 total_bytes / next_cursor 时占用显示状态不可用，且不误判有下一页', async () => {
    api.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('recall/status')) return RECALL
      if (path.startsWith('knowledge/libraries')) return LIBRARIES
      if (path.startsWith('knowledge/files')) {
        return {
          documents: [
            { doc_id: 'd1', filename: '手册.pdf', library_id: 'default', size: 2048, status: 'ready' },
          ],
          count: 1,
        }
      }
      throw new Error(`unexpected path ${path}`)
    })
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="memory-stat-storage"]')?.textContent)
      .toContain('状态不可用')
    expect(host.querySelector('[data-testid="memory-files-count"]')?.textContent)
      .toContain('共 1 条')
    expect(moreButton(host)).toBeNull()
  })
})
