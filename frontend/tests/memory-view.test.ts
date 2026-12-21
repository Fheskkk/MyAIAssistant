import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest, ApiError } from '../src/api/client'
import MemoryView from '../src/views/MemoryView.vue'

vi.mock('vue-router', () => ({
  RouterLink: { template: '<a><slot /></a>' },
}))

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

const ACCESS_VIEW = {
  state: 'ready', revision: 2,
  libraries: [
    { library_id: 'default', name: '默认知识库', ai_access: true },
    { library_id: 'notes', name: '笔记', ai_access: false },
  ],
}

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

const DOCUMENTS = [
  {
    doc_id: 'kdoc_one', filename: 'notes.md', library_id: 'default', status: 'ready',
    chunk_count: 3, size: 128, ext: 'md', error: null, created_at: '2026-11-24T00:00:00Z',
  },
  {
    doc_id: 'kdoc_two', filename: 'ideas.md', library_id: 'notes', status: 'ready',
    chunk_count: 4, size: 2048, ext: 'md', error: null, created_at: '2026-11-23T00:00:00Z',
  },
  {
    doc_id: 'kdoc_diary', filename: '2026-12-01.md', library_id: 'diary', status: 'ready',
    chunk_count: 1, size: 64, ext: 'md', error: null, created_at: '2026-12-01T00:00:00Z',
  },
]

const GALLERY_STORAGE = { items: 3, bytes: 4096, trash_items: 1, trash_bytes: 1024 }

/** 占用只看服务端全量口径：`limit=1` 拿 `total_bytes`，不遍历 documents 累加。 */
const USAGE = { documents: [], count: 0, total: 2, total_bytes: 2176, limit: 1, next_cursor: null }

function listPage(path: string): Record<string, unknown> {
  const search = new URLSearchParams(path.split('?')[1] || '')
  const libraryId = search.get('library_id')
  const status = search.get('status')
  let rows = DOCUMENTS as Record<string, unknown>[]
  if (libraryId) {
    rows = rows.filter((row) => row.library_id === libraryId)
  } else {
    // 契约：不传 library_id 时服务端默认排除日记与图库，客户端不做本地过滤。
    rows = rows.filter((row) => !['diary', 'gallery'].includes(String(row.library_id)))
  }
  if (status) rows = rows.filter((row) => row.status === status)
  return {
    documents: rows,
    count: rows.length,
    total: rows.length,
    total_bytes: rows.reduce((sum, row) => sum + Number(row.size || 0), 0),
    limit: Number(search.get('limit') || '50'),
    next_cursor: null,
  }
}

type Overrides = Partial<Record<
  'recall' | 'libraries' | 'files' | 'usage' | 'gallery' | 'access' | 'libraryIndex' | 'trash', unknown
>>

const EMPTY_TRASH = {
  items: [], next_cursor: null, count: 0, retention_days: 30, purged_expired: 0,
}

/** 后端假面：按路径前缀分发（含知识库管理卡与授权卡的请求）。 */
function mockBackend(overrides: Overrides = {}): void {
  mockedRequest.mockImplementation(async (method: string, path: string) => {
    if (method === 'PUT' && path.startsWith('knowledge/access/')) {
      if (overrides.access instanceof Error) throw overrides.access
      return ACCESS_VIEW
    }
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
    if (method === 'POST' && /^knowledge\/libraries\/[^/]+\/trash\/restore$/.test(path)) {
      return {
        restored: true, item_type: 'library', library_id: 'lib_old',
        name: '旧项目', ai_access: true, documents_restored: 2,
      }
    }
    if (path.startsWith('knowledge/libraries/') && path.endsWith('/index')) {
      if (overrides.libraryIndex instanceof Error) throw overrides.libraryIndex
      return overrides.libraryIndex ?? LIBRARIES[0].index
    }
    if (path.startsWith('knowledge/libraries')) {
      if (overrides.libraries instanceof Error) throw overrides.libraries
      if (overrides.libraries) return overrides.libraries
      return { default_library_id: 'default', libraries: LIBRARIES, count: LIBRARIES.length }
    }
    if (path.startsWith('knowledge/files')) {
      if (path.includes('status=failed')) {
        return { documents: [], count: 0, total: 0, total_bytes: 0, limit: 1, next_cursor: null }
      }
      // 记忆页自己只发 `limit=1` 取占用；资料列表由表格分页请求。
      if (path.includes('limit=1')) {
        if (overrides.usage instanceof Error) throw overrides.usage
        return overrides.usage ?? USAGE
      }
      if (overrides.files instanceof Error) throw overrides.files
      return overrides.files ?? listPage(path)
    }
    if (path === 'knowledge/access') return ACCESS_VIEW
    if (path.startsWith('knowledge/trash')) {
      if (overrides.trash instanceof Error) throw overrides.trash
      return overrides.trash ?? EMPTY_TRASH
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
    expect(statValue(host, 'stat-documents')).toContain('已入库')
    expect(statValue(host, 'stat-documents')).toContain('只统计已就绪的资料')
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
      recall: failure, libraries: failure, files: failure, usage: failure, gallery: failure,
    })
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="memory-load-failure"]')?.textContent)
      .toContain('不会用 0 冒充数据')
    expect(host.querySelectorAll('[data-testid="memory-overview"] .stat-unavailable')).toHaveLength(5)
  })

  it('占用读取失败只影响存储卡，资料列表照常', async () => {
    mockBackend({ usage: new ApiError('http', 503, '知识资料读取失败') })
    const host = mountPage()
    await flush()

    // 图库仍在：只把知识资料部分标为不可用，总占用不伪造知识部分。
    expect(statValue(host, 'stat-storage-value')).toBe('5.0 KB')
    expect(host.querySelector('[data-testid="stat-storage"]')?.textContent).toContain('知识资料不可用')
    expect(host.textContent).toContain('知识资料占用')
    expect(host.querySelector('[data-testid="knowledge-files-table"]')?.textContent)
      .toContain('notes.md')
  })

  it('服务端没给 total_bytes 时存储卡按不可用降级，不用已加载条数冒充', async () => {
    mockBackend({ usage: { documents: DOCUMENTS, count: DOCUMENTS.length, total: 3 } })
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="stat-storage"]')?.textContent).toContain('知识资料不可用')
    // 只剩图库占用；知识部分不拿 documents 的 size 累加冒充。
    expect(statValue(host, 'stat-storage-value')).toBe('5.0 KB')
    expect(host.textContent).toContain('知识资料占用')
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

describe('记忆页资料表与入口', () => {
  it('资料表只显示普通库资料，日记不进表；图库/日记入口链到既有页面', async () => {
    const host = mountPage()
    await flush()

    const table = host.querySelector('[data-testid="knowledge-files-table"]')
    expect(table).not.toBeNull()
    expect(table?.textContent).toContain('notes.md')
    expect(table?.textContent).toContain('ideas.md')
    expect(table?.textContent).not.toContain('2026-12-01.md')
    expect(host.querySelector('[data-testid="gallery-entry"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="diary-entry"]')).not.toBeNull()
    // 统一「最近删除」区域：进入时读取 /knowledge/trash 并显示空态与保留期文案。
    expect(host.querySelector('[data-testid="knowledge-trash-card"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="trash-empty"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="trash-retention"]')?.textContent).toContain('30 天')
    expect(mockedRequest.mock.calls.some((call) => String(call[1]).startsWith('knowledge/trash')))
      .toBe(true)
  })

  it('资料列表读取失败时表格显示可重试失败态，数字卡不受影响', async () => {
    mockBackend({ files: new ApiError('http', 503, '知识资料读取失败') })
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="knowledge-files-failure"]')).not.toBeNull()
    expect(statValue(host, 'stat-documents')).toContain('5')
    // 占用来自独立的 limit=1 请求，列表失败不影响存储卡。
    expect(statValue(host, 'stat-storage-value')).toBe('7.1 KB')
  })

  it('按库筛选后表格只剩该库资料', async () => {
    const host = mountPage()
    await flush()

    const select = host.querySelector('[data-testid="knowledge-list-library-filter"]') as HTMLSelectElement
    select.value = 'notes'
    select.dispatchEvent(new Event('change'))
    await flush()

    const rows = host.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr')
    expect(rows).toHaveLength(1)
    expect(rows[0].textContent).toContain('ideas.md')
  })
})

describe('记忆页保留的授权卡', () => {
  it('从最近删除恢复整库后刷新知识库管理卡、AI 授权卡与资料表', async () => {
    const libraryItem = {
      trash_id: 'tr_lib', item_type: 'library', doc_id: null,
      library_id: 'lib_old', library_name: '旧项目', filename: '旧项目',
      size: 2048, asset_id: null, trash_path: null,
      deleted_at: '2026-12-19T08:00:00Z', expires_at: '2027-01-18T08:00:00Z',
      retention_days: 30, days_remaining: 28, document_count: 2,
    }
    mockBackend({
      trash: {
        items: [libraryItem], next_cursor: null, count: 1,
        retention_days: 30, purged_expired: 0,
      },
    })
    const host = mountPage()
    await flush()
    const countGet = (prefix: string): number => mockedRequest.mock.calls.filter(
      (call) => call[0] === 'GET' && String(call[1]).startsWith(prefix)).length
    const librariesBefore = countGet('knowledge/libraries')
    const accessBefore = countGet('knowledge/access')
    const filesBefore = countGet('knowledge/files')

    ;(host.querySelector('[data-testid="trash-restore"]') as HTMLButtonElement).click()
    await flush()
    await flush()

    expect(mockedRequest.mock.calls.some((call) => call[0] === 'POST'
      && call[1] === 'knowledge/libraries/lib_old/trash/restore')).toBe(true)
    expect(countGet('knowledge/libraries')).toBeGreaterThan(librariesBefore)
    expect(countGet('knowledge/access')).toBeGreaterThan(accessBefore)
    expect(countGet('knowledge/files')).toBeGreaterThan(filesBefore)
  })

  it('知识库授权卡：渲染开关并带 expected_revision 切换', async () => {
    const host = mountPage()
    await flush()

    const toggle = host.querySelector('[data-testid="knowledge-access-toggle-notes"]') as HTMLButtonElement
    expect(toggle).not.toBeNull()
    expect(toggle.getAttribute('aria-checked')).toBe('false')

    toggle.dispatchEvent(new Event('click'))
    await flush()

    const putCall = mockedRequest.mock.calls.find(
      (call) => call[0] === 'PUT' && call[1] === 'knowledge/access/notes',
    )
    expect(putCall?.[2]).toEqual({ ai_access: true, expected_revision: 2 })
  })

  it('知识库授权卡：409 冲突后重新拉取列表并提示重试', async () => {
    mockBackend({
      access: new ApiError(
        'http', 409, '请求失败（HTTP 409）：library_access_revision_conflict',
        { current_revision: 9 },
      ),
    })
    const host = mountPage()
    await flush()

    const toggle = host.querySelector('[data-testid="knowledge-access-toggle-notes"]') as HTMLButtonElement
    toggle.dispatchEvent(new Event('click'))
    await flush()

    expect(host.querySelector('[data-testid="knowledge-access-card"]')?.textContent).toContain('重试')
  })

  it.each([
    [400, 'invalid_content', '请求格式有误，请刷新后重试。'],
    [503, 'library_access_unavailable', '授权记录暂不可写，请稍后重试。'],
  ])('知识库授权卡：%i %s 显示简短中文提示，不露出原始错误码', async (status, code, message) => {
    mockBackend({ access: new ApiError('http', status, `请求失败（HTTP ${status}）：${code}`) })
    const host = mountPage()
    await flush()

    const toggle = host.querySelector('[data-testid="knowledge-access-toggle-notes"]') as HTMLButtonElement
    toggle.dispatchEvent(new Event('click'))
    await flush()

    const card = host.querySelector('[data-testid="knowledge-access-card"]')
    expect(card?.textContent).toContain(message)
    expect(card?.textContent).not.toContain(code)
    expect(card?.textContent).not.toContain('HTTP')
  })
})
