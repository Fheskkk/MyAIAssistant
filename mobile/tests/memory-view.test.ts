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
let deleteCalls: string[] = []
/** 下一次删资料的服务端答复；null = 正常移入最近删除成功。 */
let deleteOutcome: { status: number; code: string; detail: string } | null = null

interface FakeTrashItem {
  trash_id: string
  item_type: 'document' | 'gallery' | 'library'
  doc_id: string | null
  library_id: string
  library_name: string
  filename: string
  size: number
  deleted_at: string
  expires_at: string
  retention_days: number
  days_remaining: number
  document_count: number
}

let trashItems: FakeTrashItem[] = []
let trashCalls: { method: string; path: string }[] = []
let trashListOutcome: { status: number; code: string; detail: string } | null = null
let trashRestoreOutcome: { status: number; code: string; detail: string } | null = null
let trashPurgeOutcome: { status: number; code: string; detail: string } | null = null
let trashPurgeResult = {
  purged: 2, documents_removed: 2, libraries_removed: 1,
  assets_purged: 1, files_removed: 2, bytes_freed: 2048,
}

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

function fakeError(status: number, code: string, detail: string): Error {
  // 与真实 ApiError 同形：界面按 status/code 分类，不解析中文
  return Object.assign(new Error(detail), { status, code, detail })
}

/** 假服务端：只实现本页用到的端点 + 键集游标（stub 用下标当游标）。 */
async function fakeApi(method: string, path: string): Promise<unknown> {
  requests.push(path)
  if (method === 'DELETE' && path.startsWith('knowledge/files/')) {
    deleteCalls.push(path)
    if (deleteOutcome) {
      throw fakeError(deleteOutcome.status, deleteOutcome.code, deleteOutcome.detail)
    }
    const docId = decodeURIComponent(path.slice('knowledge/files/'.length))
    // 移入最近删除：列表读面不再出现（total / total_bytes 随之减少），保留期内可恢复
    serverDocs = serverDocs.filter((doc) => doc.doc_id !== docId)
    return {
      deleted: true, trash: true, doc_id: docId, library_id: 'default',
      item_type: 'document', retention_days: 30,
      expires_at: '2099-01-01T00:00:00Z', status: 'ok',
    }
  }
  if (path.startsWith('knowledge/trash')) {
    trashCalls.push({ method, path })
    if (method === 'GET') {
      if (trashListOutcome) {
        throw fakeError(trashListOutcome.status, trashListOutcome.code,
          trashListOutcome.detail)
      }
      const params = new URLSearchParams(
        path.includes('?') ? path.slice(path.indexOf('?') + 1) : '')
      const limit = Number(params.get('limit') || String(PAGE_SIZE))
      const start = Number(params.get('cursor') || '0')
      const page = trashItems.slice(start, start + limit)
      return {
        items: page,
        next_cursor: start + limit < trashItems.length ? String(start + limit) : null,
        count: page.length,
        retention_days: 30,
        purged_expired: 0,
      }
    }
    if (method === 'DELETE') {
      if (trashPurgeOutcome) {
        throw fakeError(trashPurgeOutcome.status, trashPurgeOutcome.code,
          trashPurgeOutcome.detail)
      }
      trashItems = []
      return trashPurgeResult
    }
    if (method === 'POST' && path.endsWith('/restore')) {
      if (trashRestoreOutcome) {
        throw fakeError(trashRestoreOutcome.status, trashRestoreOutcome.code,
          trashRestoreOutcome.detail)
      }
      const docId = decodeURIComponent(
        path.slice('knowledge/trash/'.length).replace(/\/restore$/, ''))
      const item = trashItems.find((row) => row.doc_id === docId)
      if (!item) throw fakeError(404, 'document_not_found', '最近删除里没有该资料')
      trashItems = trashItems.filter((row) => row.trash_id !== item.trash_id)
      return {
        restored: true, item_type: item.item_type,
        doc_id: docId, library_id: item.library_id,
      }
    }
  }
  if (method === 'POST' && /^knowledge\/libraries\/[^/]+\/trash\/restore$/.test(path)) {
    trashCalls.push({ method, path })
    if (trashRestoreOutcome) {
      throw fakeError(trashRestoreOutcome.status, trashRestoreOutcome.code,
        trashRestoreOutcome.detail)
    }
    const libraryId = decodeURIComponent(path.split('/')[2])
    const item = trashItems.find(
      (row) => row.item_type === 'library' && row.library_id === libraryId)
    if (!item) throw fakeError(404, 'library_not_found', '知识库不存在')
    trashItems = trashItems.filter((row) => row.trash_id !== item.trash_id)
    return {
      restored: true, item_type: 'library', library_id: libraryId,
      name: item.filename, ai_access: false,
      documents_restored: item.document_count || 0,
    }
  }
  if (path.startsWith('recall/status')) return RECALL
  if (path.startsWith('knowledge/libraries')) return LIBRARIES
  if (!path.startsWith('knowledge/files')) throw new Error(`unexpected path ${path}`)

  const params = new URLSearchParams(path.includes('?') ? path.slice(path.indexOf('?') + 1) : '')
  let rows = serverDocs.slice()
  const libraryId = params.get('library_id')
  // 与服务端一致：不传 library_id 时默认排除日记与图库
  if (libraryId) rows = rows.filter((doc) => doc.library_id === libraryId)
  else rows = rows.filter((doc) => doc.library_id !== 'diary' && doc.library_id !== 'gallery')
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

function deleteButtons(host: HTMLElement): HTMLElement[] {
  return [...host.querySelectorAll('[data-testid="memory-file-delete"]')] as HTMLElement[]
}

function confirmBox(host: HTMLElement): HTMLElement | null {
  return host.querySelector('[data-testid="memory-delete-confirm"]')
}

async function deleteThenConfirm(host: HTMLElement): Promise<void> {
  deleteButtons(host)[0]?.click()
  await flush()
  ;(host.querySelector('[data-testid="memory-delete-confirm-yes"]') as HTMLElement | null)
    ?.click()
  await flush()
}

beforeEach(() => {
  document.body.innerHTML = ''
  seedDocs()
  requests = []
  deleteCalls = []
  deleteOutcome = null
  trashItems = []
  trashCalls = []
  trashListOutcome = null
  trashRestoreOutcome = null
  trashPurgeOutcome = null
  trashPurgeResult = {
    purged: 2, documents_removed: 2, libraries_removed: 1,
    assets_purged: 1, files_removed: 2, bytes_freed: 2048,
  }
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

describe('MemoryView 删除资料（移入最近删除、保留期内可恢复）', () => {
  it('默认列表不传 library_id（日记/图库由服务端排除），删除走唯一入口', async () => {
    const host = mount()
    await flush()

    const firstPage = fileRequests().filter((path) => path.includes('limit=50'))
    expect(firstPage.length).toBeGreaterThan(0)
    for (const path of firstPage) expect(path).not.toContain('library_id=')

    await deleteThenConfirm(host)

    expect(deleteCalls).toHaveLength(1)
    expect(deleteCalls[0]).toBe('knowledge/files/default-001')
    // 旧入口（/files*、库级 files、库恢复）一律不调用
    for (const path of deleteCalls) {
      expect(path).not.toMatch(/^files\//)
      expect(path).not.toContain('/restore')
      expect(path).not.toContain('libraries/')
    }
  })

  it('删除前二次确认：文案写明移入最近删除、保留期内可恢复；取消不发请求', async () => {
    const host = mount()
    await flush()

    deleteButtons(host)[0].click()
    await flush()

    const box = confirmBox(host)
    expect(box).not.toBeNull()
    expect(box?.textContent).toContain('移入最近删除')
    expect(box?.textContent).toContain('保留期内可恢复')
    expect(box?.textContent).toContain('永久删除')
    expect(box?.textContent).toContain('释放空间')
    expect(box?.textContent).not.toContain('不可恢复')
    expect(deleteCalls).toHaveLength(0)
    expect(fileNames(host)).toHaveLength(PAGE_SIZE)

    ;(host.querySelector('[data-testid="memory-delete-cancel"]') as HTMLElement).click()
    await flush()

    expect(confirmBox(host)).toBeNull()
    expect(deleteCalls).toHaveLength(0)
    expect(fileNames(host)).toHaveLength(PAGE_SIZE)
  })

  it('200：本地立即移除该条，提示移入最近删除与保留天数，并按服务端刷新 total / total_bytes', async () => {
    const host = mount()
    await flush()
    const removed = fileNames(host)[0]
    expect(host.querySelector('[data-testid="memory-files-count"]')?.textContent)
      .toContain('共 120 条')
    expect(host.querySelector('[data-testid="memory-stat-storage"]')?.textContent)
      .toContain('120.0 KB')

    await deleteThenConfirm(host)

    expect(confirmBox(host)).toBeNull()
    expect(fileNames(host)).not.toContain(removed)
    expect(fileNames(host)).toHaveLength(PAGE_SIZE - 1)
    const notice = host.querySelector('[data-testid="memory-delete-notice"]')?.textContent || ''
    expect(notice).toContain('移入最近删除')
    expect(notice).toContain('30 天内可恢复')
    expect(notice).not.toContain('不可恢复')
    expect(host.querySelector('[data-testid="memory-files-count"]')?.textContent)
      .toContain('共 119 条')
    expect(host.querySelector('[data-testid="memory-stat-storage"]')?.textContent)
      .toContain('119.0 KB')
    // 删除后仍以服务端 limit=1 的全量口径复核，不靠本地累加
    expect(fileRequests().filter((path) => path.includes('limit=1')).length)
      .toBeGreaterThanOrEqual(4)
  })

  it('404：视为已删除，从本地列表移除并提示，不报错误', async () => {
    deleteOutcome = { status: 404, code: 'not_found', detail: '资料不存在' }
    const host = mount()
    await flush()
    const removed = fileNames(host)[0]

    await deleteThenConfirm(host)

    expect(deleteCalls).toHaveLength(1)
    expect(fileNames(host)).not.toContain(removed)
    expect(host.querySelector('[data-testid="memory-delete-notice"]')?.textContent)
      .toContain('已不存在')
    expect(host.querySelector('[data-testid="memory-delete-issue"]')).toBeNull()
  })

  it('403 library_readonly：条目保留、提示只读，且不给重试', async () => {
    deleteOutcome = { status: 403, code: 'library_readonly', detail: '日记库只读' }
    const host = mount()
    await flush()

    await deleteThenConfirm(host)

    expect(deleteCalls).toHaveLength(1)
    expect(fileNames(host)).toHaveLength(PAGE_SIZE)
    expect(host.querySelector('[data-testid="memory-delete-issue"]')?.textContent)
      .toContain('只读')
    expect(host.querySelector('[data-testid="memory-delete-retry"]')).toBeNull()
    expect(host.querySelector('[data-testid="memory-delete-notice"]')).toBeNull()
  })

  it('409 library_directory_managed：条目保留、提示目录同步资料不可删，且不给重试', async () => {
    deleteOutcome = {
      status: 409, code: 'library_directory_managed',
      detail: '目录同步的资料由源目录管理',
    }
    const host = mount()
    await flush()

    await deleteThenConfirm(host)

    expect(deleteCalls).toHaveLength(1)
    expect(fileNames(host)).toHaveLength(PAGE_SIZE)
    expect(host.querySelector('[data-testid="memory-delete-issue"]')?.textContent)
      .toContain('目录同步')
    expect(host.querySelector('[data-testid="memory-delete-retry"]')).toBeNull()
  })

  it('503 pg_failed：条目保留可重试，重试成功后移除', async () => {
    deleteOutcome = { status: 503, code: 'pg_failed', detail: '数据库暂时不可用' }
    const host = mount()
    await flush()
    const removed = fileNames(host)[0]

    await deleteThenConfirm(host)

    expect(fileNames(host)).toContain(removed)
    expect(host.querySelector('[data-testid="memory-delete-issue"]')?.textContent)
      .toContain('稍后重试')
    const retry = host.querySelector('[data-testid="memory-delete-retry"]') as HTMLElement | null
    expect(retry).not.toBeNull()

    deleteOutcome = null
    retry?.click()
    await flush()

    expect(deleteCalls).toHaveLength(2)
    expect(fileNames(host)).not.toContain(removed)
    expect(host.querySelector('[data-testid="memory-delete-issue"]')).toBeNull()
    expect(host.querySelector('[data-testid="memory-delete-notice"]')?.textContent)
      .toContain('移入最近删除')
  })

  it('日记资料只读：不给删除入口，只显示只读标记', async () => {
    api.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('recall/status')) return RECALL
      if (path.startsWith('knowledge/libraries')) return LIBRARIES
      if (path.startsWith('knowledge/files')) {
        return {
          documents: [
            {
              doc_id: 'diary-1',
              filename: '日记-2026-12-18.md',
              library_id: 'diary',
              size: 512,
              status: 'ready',
            },
          ],
          count: 1,
          total: 1,
          total_bytes: 512,
          limit: PAGE_SIZE,
          next_cursor: null,
        }
      }
      throw new Error(`unexpected path ${path}`)
    })
    const host = mount()
    await flush()

    expect(fileNames(host)).toEqual(['日记-2026-12-18.md'])
    expect(deleteButtons(host)).toHaveLength(0)
    expect(host.querySelector('[data-testid="memory-file-readonly"]')?.textContent)
      .toContain('只读')
  })

  it('410 endpoint_gone：列表提示升级且不给「重试」，不假装空列表', async () => {
    api.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('recall/status')) return RECALL
      if (path.startsWith('knowledge/libraries')) return LIBRARIES
      if (path.startsWith('knowledge/files')) {
        throw fakeError(410, 'endpoint_gone', '旧资料入口已下线')
      }
      throw new Error(`unexpected path ${path}`)
    })
    const host = mount()
    await flush()

    const block = host.querySelector('[data-testid="memory-files-unavailable"]')
    expect(block).not.toBeNull()
    expect(block?.textContent).toContain('410')
    expect(block?.textContent).toContain('升级')
    expect(block?.querySelector('button')).toBeNull()
    // 顶部部分失败横幅同样不给「重试」，避免误导
    const banner = host.querySelector('[data-testid="memory-partial-failure"]')
    expect(banner?.textContent).toContain('410')
    expect(banner?.querySelector('button')).toBeNull()
    expect(host.querySelector('[data-testid="memory-file-item"]')).toBeNull()
    expect(host.querySelector('[data-testid="memory-files-empty"]')).toBeNull()
  })
})

describe('MemoryView 最近删除（统一回收站覆盖层）', () => {
  function seedTrash(): void {
    trashItems = [
      {
        trash_id: 'tr_1', item_type: 'document', doc_id: 'default-001',
        library_id: 'default', library_name: '默认知识库', filename: '默认-001.md',
        size: 1024, deleted_at: '2026-12-20T12:00:00Z',
        expires_at: '2027-01-19T12:00:00Z', retention_days: 30,
        days_remaining: 29, document_count: 1,
      },
      {
        trash_id: 'tr_2', item_type: 'library', doc_id: null,
        library_id: 'lib_old', library_name: '旧项目', filename: '旧项目',
        size: 2048, deleted_at: '2026-12-19T12:00:00Z',
        expires_at: '2027-01-18T12:00:00Z', retention_days: 30,
        days_remaining: 28, document_count: 4,
      },
    ]
  }

  async function openTrash(host: HTMLElement): Promise<void> {
    ;(host.querySelector('[data-testid="memory-trash-entry"]') as HTMLElement).click()
    await flush()
  }

  function trashRows(host: HTMLElement): HTMLElement[] {
    return [...host.querySelectorAll('[data-testid="memory-trash-item"]')] as HTMLElement[]
  }

  it('入口打开覆盖层：读取 /knowledge/trash，列出已删文件与已删知识库及剩余天数', async () => {
    seedTrash()
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="memory-trash-entry"]')).not.toBeNull()
    await openTrash(host)

    expect(host.querySelector('[data-testid="memory-trash-overlay"]')).not.toBeNull()
    expect(trashCalls.some((call) => call.method === 'GET'
      && call.path.startsWith('knowledge/trash'))).toBe(true)
    const rows = trashRows(host)
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('默认-001.md')
    expect(rows[0].textContent).toContain('默认知识库')
    expect(rows[0].textContent).toContain('资料文件')
    expect(rows[0].textContent).toContain('剩余 29 天')
    expect(rows[1].textContent).toContain('旧项目')
    expect(rows[1].textContent).toContain('知识库')
    expect(rows[1].textContent).toContain('4 份资料')
    expect(rows[1].textContent).toContain('恢复整库')

    ;(host.querySelector('[data-testid="memory-trash-close"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="memory-trash-overlay"]')).toBeNull()
  })

  it('恢复资料走统一恢复接口，恢复整库走库恢复接口，成功后移除条目并提示', async () => {
    seedTrash()
    const host = mount()
    await flush()
    await openTrash(host)

    ;(trashRows(host)[0].querySelector('[data-testid="memory-trash-restore"]') as HTMLElement).click()
    await flush()

    expect(trashCalls.some((call) => call.method === 'POST'
      && call.path === 'knowledge/trash/default-001/restore')).toBe(true)
    expect(trashRows(host)).toHaveLength(1)
    expect(host.querySelector('[data-testid="memory-trash-notice"]')?.textContent)
      .toContain('已恢复「默认-001.md」')

    ;(trashRows(host)[0].querySelector('[data-testid="memory-trash-restore"]') as HTMLElement).click()
    await flush()

    expect(trashCalls.some((call) => call.method === 'POST'
      && call.path === 'knowledge/libraries/lib_old/trash/restore')).toBe(true)
    expect(host.querySelector('[data-testid="memory-trash-notice"]')?.textContent)
      .toContain('已恢复知识库「旧项目」')
    expect(host.querySelector('[data-testid="memory-trash-notice"]')?.textContent)
      .toContain('4 份资料')
    expect(trashRows(host)).toHaveLength(0)
    expect(host.querySelector('[data-testid="memory-trash-empty"]')?.textContent)
      .toContain('最近删除是空的')
  })

  it('整库恢复重名冲突 409：提示先改名，条目保留在最近删除里', async () => {
    trashItems = [{
      trash_id: 'tr_2', item_type: 'library', doc_id: null,
      library_id: 'lib_old', library_name: '旧项目', filename: '旧项目',
      size: 2048, deleted_at: '2026-12-19T12:00:00Z',
      expires_at: '2027-01-18T12:00:00Z', retention_days: 30,
      days_remaining: 28, document_count: 4,
    }]
    trashRestoreOutcome = {
      status: 409, code: 'library_name_conflict', detail: '已有同名知识库「旧项目」',
    }
    const host = mount()
    await flush()
    await openTrash(host)

    ;(trashRows(host)[0].querySelector('[data-testid="memory-trash-restore"]') as HTMLElement).click()
    await flush()

    expect(host.querySelector('[data-testid="memory-trash-error"]')?.textContent)
      .toContain('已有同名知识库')
    expect(trashRows(host)).toHaveLength(1)
  })

  it('清空最近删除需要二次确认，成功后提示永久删除并释放空间', async () => {
    seedTrash()
    const host = mount()
    await flush()
    await openTrash(host)

    const purge = host.querySelector('[data-testid="memory-trash-purge"]') as HTMLElement
    purge.click()
    await flush()
    expect(trashCalls.some((call) => call.method === 'DELETE')).toBe(false)
    expect(purge.textContent).toContain('确认清空')
    expect(host.querySelector('[data-testid="memory-trash-purge-note"]')?.textContent)
      .toContain('永久删除')

    purge.click()
    await flush()

    expect(trashCalls.some((call) => call.method === 'DELETE'
      && call.path === 'knowledge/trash?confirm=1')).toBe(true)
    const notice = host.querySelector('[data-testid="memory-trash-notice"]')?.textContent || ''
    expect(notice).toContain('永久删除 2 份资料')
    expect(notice).toContain('1 个知识库')
    expect(notice).toContain('释放')
    expect(host.querySelector('[data-testid="memory-trash-empty"]')).not.toBeNull()
  })

  it('清空失败（400 confirm_required）提示原因并保留条目', async () => {
    seedTrash()
    trashPurgeOutcome = { status: 400, code: 'confirm_required', detail: '需要显式确认' }
    const host = mount()
    await flush()
    await openTrash(host)

    const purge = host.querySelector('[data-testid="memory-trash-purge"]') as HTMLElement
    purge.click()
    await flush()
    purge.click()
    await flush()

    expect(host.querySelector('[data-testid="memory-trash-error"]')?.textContent)
      .toContain('显式确认')
    expect(trashRows(host)).toHaveLength(2)
  })

  it('最近删除分页：先加载第一页，点显示更多按游标累积且末页移除按钮', async () => {
    trashItems = Array.from({ length: 60 }, (_, index) => ({
      trash_id: `tr_${index}`,
      item_type: 'document',
      doc_id: `doc-${index}`,
      library_id: 'default',
      library_name: '默认知识库',
      filename: `file-${String(index).padStart(3, '0')}.md`,
      size: 1024,
      deleted_at: '2026-12-20T12:00:00Z',
      expires_at: '2027-01-19T12:00:00Z',
      retention_days: 30,
      days_remaining: 29,
      document_count: 1,
    }))
    const host = mount()
    await flush()
    await openTrash(host)

    expect(trashRows(host)).toHaveLength(50)
    const more = host.querySelector('[data-testid="memory-trash-more"]') as HTMLElement
    expect(more).not.toBeNull()
    more.click()
    await flush()

    expect(trashRows(host)).toHaveLength(60)
    expect(host.querySelector('[data-testid="memory-trash-more"]')).toBeNull()
    const listCalls = trashCalls.filter((call) => call.method === 'GET')
    expect(listCalls).toHaveLength(2)
    expect(listCalls[1].path).toContain('cursor=50')
  })

  it('最近删除加载失败：显示错误与重试，不显示空态；重试成功后恢复列表', async () => {
    seedTrash()
    trashListOutcome = { status: 503, code: 'pg_failed', detail: '最近删除读取失败' }
    const host = mount()
    await flush()
    await openTrash(host)

    expect(host.querySelector('[data-testid="memory-trash-error"]')?.textContent)
      .toContain('暂时不可用')
    expect(host.querySelector('[data-testid="memory-trash-empty"]')).toBeNull()
    expect(trashRows(host)).toHaveLength(0)

    trashListOutcome = null
    ;(host.querySelector('[data-testid="memory-trash-refresh"]') as HTMLElement).click()
    await flush()

    expect(host.querySelector('[data-testid="memory-trash-error"]')).toBeNull()
    expect(trashRows(host)).toHaveLength(2)
  })
})
