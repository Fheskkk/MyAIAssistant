import { createApp, defineComponent, h, reactive } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest, ApiError } from '../src/api/client'
import KnowledgeFilesTable from '../src/views/settings/KnowledgeFilesTable.vue'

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
  { library_id: 'default', name: '默认知识库' },
  { library_id: 'notes', name: '笔记' },
]

type Row = Record<string, unknown>

function doc(overrides: Row = {}): Row {
  return {
    doc_id: 'kdoc_one',
    filename: 'notes.md',
    library_id: 'default',
    status: 'ready',
    chunk_count: 3,
    size: 128,
    ext: 'md',
    error: null,
    created_at: '2026-11-24T00:00:00Z',
    ...overrides,
  }
}

function makeDocs(count: number, overrides: (index: number) => Row = () => ({})): Row[] {
  return Array.from({ length: count }, (_, index) => doc({
    doc_id: `kdoc_${index}`,
    filename: `note-${String(index).padStart(3, '0')}.md`,
    ...overrides(index),
  }))
}

interface PageBody {
  documents: Row[]
  count: number
  total: number
  total_bytes: number
  limit: number
  next_cursor: string | null
}

/** 服务端假面：按 library_id / status 过滤，游标是下一页的偏移量。 */
function pageFor(all: Row[], path: string): PageBody {
  const search = new URLSearchParams(path.split('?')[1] || '')
  const libraryId = search.get('library_id')
  const status = search.get('status')
  const limit = Number(search.get('limit') || '50')
  const cursor = search.get('cursor')
  let rows = all
  if (libraryId) {
    rows = rows.filter((row) => String(row.library_id || 'default') === libraryId)
  }
  if (status) rows = rows.filter((row) => String(row.status) === status)
  const start = cursor ? Number(cursor) : 0
  const slice = rows.slice(start, start + limit)
  const next = start + limit < rows.length ? String(start + limit) : null
  return {
    documents: slice,
    count: slice.length,
    total: rows.length,
    total_bytes: rows.reduce((sum, row) => sum + Number(row.size || 0), 0),
    limit,
    next_cursor: next,
  }
}

/** 服务端假面：GET 列表按 library_id / status 过滤；DELETE 默认成功。 */
function serve(rows: Row[], onDelete?: (docId: string) => unknown): void {
  mockedRequest.mockImplementation(async (method: string, path: string) => {
    if (method === 'DELETE') {
      const docId = decodeURIComponent(path.replace(/^knowledge\/files\//, ''))
      return onDelete ? onDelete(docId) : {
        deleted: true, trash: true, doc_id: docId, library_id: 'default',
        item_type: 'document', retention_days: 30,
        expires_at: '2027-01-19T12:00:00Z', status: 'ok',
      }
    }
    if (path.startsWith('knowledge/files?')) return pageFor(rows, path)
    return {}
  })
}

function mountTable(props: {
  libraries?: { library_id: string; name: string }[]
  librariesReady?: boolean
  fixedLibraryId?: string
} = {}): {
  host: HTMLElement
  vm: any
  setFixedLibraryId: (value: string) => Promise<void>
} {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const state = reactive<{ fixedLibraryId: string | undefined }>({
    fixedLibraryId: props.fixedLibraryId,
  })
  let tableVm: any = null
  const Root = defineComponent({
    setup() {
      return () => {
        const childProps: Record<string, unknown> = {
          libraries: props.libraries ?? LIBRARIES,
          librariesReady: props.librariesReady ?? true,
          ref: (el: any) => { tableVm = el },
        }
        if (state.fixedLibraryId !== undefined) {
          childProps.fixedLibraryId = state.fixedLibraryId
        }
        return h(KnowledgeFilesTable, childProps)
      }
    },
  })
  createApp(Root).mount(host)
  return {
    host,
    get vm() { return tableVm },
    async setFixedLibraryId(value: string) {
      state.fixedLibraryId = value
      await flush()
    },
  }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
}

function rows(host: HTMLElement): Element[] {
  return Array.from(host.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr'))
}

function paths(): string[] {
  return mockedRequest.mock.calls.map((call) => String(call[1]))
}

/** 翻页请求（排除 `status=failed` 的失败数统计）。 */
function pageCalls(): string[] {
  return paths().filter(
    (path) => path.startsWith('knowledge/files?') && !path.includes('status=failed'))
}

function failedCalls(): string[] {
  return paths().filter((path) => path.startsWith('knowledge/files?') && path.includes('status=failed'))
}

function summary(host: HTMLElement): string {
  return host.querySelector('[data-testid="knowledge-files-summary"]')?.textContent || ''
}

function selectLibrary(host: HTMLElement, value: string): void {
  const select = host.querySelector(
    '[data-testid="knowledge-list-library-filter"]') as HTMLSelectElement
  select.value = value
  select.dispatchEvent(new Event('change'))
}

beforeEach(() => {
  mockedRequest.mockReset()
  serve([doc({})])
  vi.stubGlobal('fetch', vi.fn())
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
})

describe('KnowledgeFilesTable', () => {
  it('表格显示文件名/所属库/类型/大小/更新时间/索引状态，并给出总数与占用', async () => {
    const { host } = mountTable()
    await flush()

    const head = host.querySelector('[data-testid="knowledge-files-table"] thead')?.textContent || ''
    for (const label of ['文件名', '所属库', '类型', '大小', '更新时间', '索引状态']) {
      expect(head).toContain(label)
    }
    const row = rows(host)[0]
    expect(row.textContent).toContain('notes.md')
    expect(row.textContent).toContain('默认知识库')
    expect(row.textContent).toContain('MD')
    expect(row.textContent).toContain('128 B')
    // 接口未提供 updated_at：如实显示「—」，不拿入库时间冒充。
    expect(row.textContent).toContain('—')
    expect(row.textContent).toContain('已就绪')
    // 只在真的有缺失时提示（旧服务端），不写死一句旧文案。
    expect(host.querySelector('[data-testid="files-updated-note"]')?.textContent)
      .toContain('当前服务端未返回更新时间')
    expect(summary(host)).toContain('共 1 件资料')
    expect(host.querySelector('[data-testid="knowledge-files-bytes"]')?.textContent)
      .toContain('占用 128 B')
  })

  it('服务端返回 updated_at 时显示真实时间，且不再提示字段缺失', async () => {
    serve([doc({
      updated_at: '2026-12-02T09:30:00+08:00',
      created_at: '2026-11-24T00:00:00+08:00',
    })])
    const { host } = mountTable()
    await flush()

    const row = rows(host)[0]
    expect(row.textContent).toContain('2026-12-02')
    expect(row.textContent).not.toContain('—')
    expect(host.querySelector('[data-testid="files-updated-note"]')).toBeNull()
  })

  it('部分资料缺 updated_at 时只提示缺失的条数', async () => {
    serve([
      doc({ doc_id: 'k1', filename: 'a.md', updated_at: '2026-12-02T09:30:00+08:00' }),
      doc({ doc_id: 'k2', filename: 'b.md' }),
    ])
    const { host } = mountTable()
    await flush()

    expect(host.querySelector('[data-testid="files-updated-note"]')?.textContent)
      .toContain('有 1 件资料没有更新时间')
  })

  it('默认列表请求不带 library_id（服务端已隐藏日记/图库），客户端不做本地过滤', async () => {
    serve([
      doc({ doc_id: 'k1', filename: 'note.md' }),
      doc({ doc_id: 'k2', filename: 'report.md', library_id: 'notes' }),
    ])
    const { host } = mountTable()
    await flush()

    // 服务端默认口径就是普通资料；前端原样呈现，不再按 library_id 二次筛。
    expect(rows(host)).toHaveLength(2)
    expect(rows(host).map((row) => row.textContent).join(' ')).toContain('report.md')
    expect(pageCalls()[0]).not.toContain('library_id=')
  })

  it('库选择器排除日记、图库与已退役的 default（筛选与上传归属都只列普通库）', async () => {
    serve([])
    const { host } = mountTable({
      libraries: [
        ...LIBRARIES,
        { library_id: 'diary', name: '日记' },
        { library_id: 'gallery', name: '图库' },
      ],
    })
    await flush()

    const options = (testid: string): string[] => Array.from(
      host.querySelectorAll(`[data-testid="${testid}"] option`),
    ).map((option) => (option as HTMLOptionElement).value)
    expect(options('knowledge-list-library-filter')).toEqual(['', 'notes'])
    expect(options('knowledge-library-select')).toEqual(['notes'])
  })

  it('按 next_cursor 逐页累积，末页（next_cursor=null）停止加载', async () => {
    serve(makeDocs(120))
    const { host } = mountTable()
    await flush()

    expect(rows(host)).toHaveLength(50)
    expect(summary(host)).toContain('共 120 件资料')
    expect(host.querySelector('[data-testid="knowledge-files-truncated"]')?.textContent)
      .toContain('已显示 50 条，共 120 条')

    ;(host.querySelector('[data-testid="knowledge-files-show-more"]') as HTMLButtonElement).click()
    await flush()
    expect(rows(host)).toHaveLength(100)

    ;(host.querySelector('[data-testid="knowledge-files-show-more"]') as HTMLButtonElement).click()
    await flush()
    expect(rows(host)).toHaveLength(120)
    // 末页：按钮消失，再没有第 4 次请求。
    expect(host.querySelector('[data-testid="knowledge-files-show-more"]')).toBeNull()
    expect(host.querySelector('[data-testid="knowledge-files-truncated"]')).toBeNull()

    const pages = pageCalls()
    expect(pages).toHaveLength(3)
    expect(pages[0]).toContain('limit=50')
    expect(pages[0]).not.toContain('cursor=')
    expect(pages[1]).toContain('cursor=50')
    expect(pages[2]).toContain('cursor=100')
  })

  it('按库筛选传 library_id 并回到第一页，不做本地筛选', async () => {
    serve([
      ...makeDocs(60),
      doc({ doc_id: 'kdoc_note', filename: 'ideas.md', library_id: 'notes' }),
    ])
    const { host } = mountTable()
    await flush()
    expect(rows(host)).toHaveLength(50)

    selectLibrary(host, 'notes')
    await flush()

    expect(rows(host)).toHaveLength(1)
    expect(rows(host)[0].textContent).toContain('ideas.md')
    expect(summary(host)).toContain('共 1 件资料')
    const lastPage = pageCalls().at(-1) || ''
    expect(lastPage).toContain('library_id=notes')
    expect(lastPage).not.toContain('cursor=')
    // 失败数统计也要跟当前库口径一致。
    expect(failedCalls().at(-1) || '').toContain('library_id=notes')

    selectLibrary(host, '')
    await flush()
    expect(rows(host)).toHaveLength(50)
    expect(pageCalls().at(-1) || '').not.toContain('library_id=')
  })

  it('总数、占用与失败数都用服务端全量口径，不由已加载页推算', async () => {
    mockedRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.includes('status=failed')) {
        return { documents: [], count: 0, total: 7, total_bytes: 0, limit: 1, next_cursor: null }
      }
      return {
        documents: [doc({})],
        count: 1,
        total: 60,
        total_bytes: 2 * 1024 * 1024,
        limit: 50,
        next_cursor: null,
      }
    })
    const { host } = mountTable()
    await flush()

    expect(rows(host)).toHaveLength(1)
    expect(summary(host)).toContain('共 60 件资料')
    expect(host.querySelector('[data-testid="knowledge-files-bytes"]')?.textContent)
      .toContain('占用 2.0 MB')
    expect(host.querySelector('[data-testid="knowledge-files-partial"]')?.textContent)
      .toContain('有 7 件资料处理失败')
  })

  it('库清单不可用时不显示筛选下拉，并说明原因', async () => {
    const { host } = mountTable({ libraries: [], librariesReady: false })
    await flush()

    expect(host.querySelector('[data-testid="knowledge-list-library-filter"]')).toBeNull()
    expect(host.textContent).toContain('库清单不可用，暂不能按库筛选')
    expect(host.textContent).toContain('notes.md')
  })

  it('筛到空库显示「这个库里还没有资料」，可一键看全部库', async () => {
    serve([
      doc({ doc_id: 'k1', filename: 'note.md', library_id: 'default' }),
      doc({ doc_id: 'k2', filename: 'ideas.md', library_id: 'notes' }),
    ])
    const { host } = mountTable({
      libraries: [...LIBRARIES, { library_id: 'empty', name: '空库' }],
    })
    await flush()

    selectLibrary(host, 'empty')
    await flush()

    const empty = host.querySelector('[data-testid="knowledge-files-filter-empty"]')
    expect(empty?.textContent).toContain('这个库里还没有资料')
    expect(rows(host)).toHaveLength(0)

    ;(empty?.querySelector('button') as HTMLButtonElement).click()
    await flush()
    expect(rows(host)).toHaveLength(2)
  })

  it('空列表显示空态；列表读取失败显示失败态并可重试', async () => {
    serve([])
    const first = mountTable()
    await flush()
    expect(first.host.querySelector('[data-testid="knowledge-files-empty"]')).not.toBeNull()
    expect(summary(first.host)).toContain('共 0 件资料')

    document.body.innerHTML = ''
    mockedRequest.mockImplementation(async () => {
      throw new Error('后端不可达')
    })
    const { host } = mountTable()
    await flush()
    expect(host.querySelector('[data-testid="knowledge-files-failure"]')?.textContent)
      .toContain('后端不可达')

    serve([doc({})])
    ;(host.querySelector('[data-testid="knowledge-files-retry"]') as HTMLButtonElement).click()
    await flush()
    expect(rows(host)).toHaveLength(1)
  })

  it('上传后回到第一页并刷新（保留归属库，POST /knowledge/files）', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 201,
      json: async () => ({ status: 'ready', doc_id: 'kdoc_new' }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    serve(makeDocs(120))
    const { host, vm } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-files-show-more"]') as HTMLButtonElement).click()
    await flush()
    expect(rows(host)).toHaveLength(100)

    const select = host.querySelector('[data-testid="knowledge-library-select"]') as HTMLSelectElement
    select.value = 'notes'
    select.dispatchEvent(new Event('change'))
    await flush()

    await vm.upload(new File(['# note'], 'note.md', { type: 'text/markdown' }))
    await flush()

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const call = fetchMock.mock.calls[0] as unknown as [string, { body: FormData }]
    expect(String(call[0])).toContain('knowledge/files')
    expect(call[1].body.get('library_id')).toBe('notes')
    // 回到第一页：只保留第一页的 50 条，且最后一次翻页请求没有 cursor。
    expect(rows(host)).toHaveLength(50)
    expect(pageCalls().at(-1) || '').not.toContain('cursor=')
  })

  it('上传未选库时不发请求并提示先选库（不再兜底默认库）', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    serve([])
    const { host, vm } = mountTable({ libraries: [] })
    await flush()
    await vm.upload(new File(['# note'], 'note.md', { type: 'text/markdown' }))
    await flush()
    expect(fetchMock).not.toHaveBeenCalled()
    expect(host.textContent).toContain('请先选择要上传到的知识库')
  })

  it('上传失败优先显示中文 detail，而不是英文错误码', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: false,
      status: 400,
      json: async () => ({ error: 'invalid_library', detail: '请先选择要上传到的知识库' }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    serve([])
    const { host, vm } = mountTable({ fixedLibraryId: 'notes' })
    await flush()
    await vm.upload(new File(['# note'], 'note.md', { type: 'text/markdown' }))
    await flush()
    const text = host.textContent || ''
    expect(text).toContain('请先选择要上传到的知识库')
    expect(text).not.toContain('invalid_library')
  })

  it('单库模式：只查当前库，不显示筛选/归属下拉与所属库列，并标明上传到当前库', async () => {
    serve([doc({ doc_id: 'k1', filename: 'note.md', library_id: 'notes' })])
    const { host } = mountTable({ fixedLibraryId: 'notes' })
    await flush()

    expect(pageCalls()[0]).toContain('library_id=notes')
    expect(host.querySelector('[data-testid="knowledge-list-library-filter"]')).toBeNull()
    expect(host.querySelector('[data-testid="knowledge-library-select"]')).toBeNull()
    expect(host.querySelector('[data-testid="files-filter-unavailable"]')).toBeNull()
    expect(host.querySelector('[data-testid="knowledge-files-owner"]')?.textContent)
      .toContain('上传到：笔记')
    const head = host.querySelector('[data-testid="knowledge-files-table"] thead')?.textContent || ''
    expect(head).not.toContain('所属库')
    expect(rows(host)[0].textContent).toContain('note.md')
  })

  it('单库模式上传固定归入当前库，不受多库「归属」下拉影响', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 201,
      json: async () => ({ status: 'ready', doc_id: 'kdoc_new' }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    serve([])
    const { vm } = mountTable({
      libraries: [
        { library_id: 'default', name: '默认知识库' },
        { library_id: 'notes', name: '笔记' },
        { library_id: 'lib_target', name: '目标库' },
      ],
      fixedLibraryId: 'lib_target',
    })
    await flush()
    await vm.upload(new File(['# note'], 'note.md', { type: 'text/markdown' }))
    await flush()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const call = fetchMock.mock.calls[0] as unknown as [string, { body: FormData }]
    expect(call[1].body.get('library_id')).toBe('lib_target')
  })

  it('单库模式未指定库（空串）时上传被拦下、不发请求且上传入口禁用', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    serve([])
    const { host, vm } = mountTable({ fixedLibraryId: '' })
    await flush()
    expect((host.querySelector('[data-testid="knowledge-file-input"]') as HTMLInputElement).disabled)
      .toBe(true)
    await vm.upload(new File(['# note'], 'note.md', { type: 'text/markdown' }))
    await flush()
    expect(fetchMock).not.toHaveBeenCalled()
    expect(host.textContent).toContain('请先选择要上传到的知识库')
  })

  it('单库模式切换库回第一页重拉；改成空串后上传同样被拦下；旧库迟到响应不覆盖新库', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    let releaseNotes: ((value: unknown) => void) | null = null
    mockedRequest.mockImplementation((_method: string, path: string) => {
      if (path.includes('status=failed')) {
        return Promise.resolve({ documents: [], count: 0, total: 0, total_bytes: 0, limit: 1, next_cursor: null })
      }
      if (path.includes('library_id=notes')) {
        return new Promise((resolve) => { releaseNotes = resolve })
      }
      if (path.includes('library_id=work')) {
        return Promise.resolve(pageFor([
          doc({ doc_id: 'k_work', filename: 'work.md', library_id: 'work' }),
        ], path))
      }
      return Promise.resolve(pageFor([], path))
    })
    const { host, vm, setFixedLibraryId } = mountTable({
      libraries: [
        { library_id: 'notes', name: '笔记' },
        { library_id: 'work', name: '工作' },
      ],
      fixedLibraryId: 'notes',
    })
    await flush()
    await setFixedLibraryId('work')
    await flush()
    expect(pageCalls().at(-1) || '').toContain('library_id=work')
    expect(pageCalls().at(-1) || '').not.toContain('cursor=')
    expect(host.textContent).toContain('work.md')

    // 旧库（notes）的响应现在才回来：不得覆盖新库列表。
    releaseNotes?.({
      documents: [doc({ doc_id: 'k_old', filename: 'old.md', library_id: 'notes' })],
      count: 1, total: 1, total_bytes: 128, limit: 50, next_cursor: null,
    })
    await flush()
    expect(host.textContent).toContain('work.md')
    expect(host.textContent).not.toContain('old.md')

    await setFixedLibraryId('')
    await vm.upload(new File(['# note'], 'note.md', { type: 'text/markdown' }))
    await flush()
    expect(fetchMock).not.toHaveBeenCalled()
    expect(host.textContent).toContain('请先选择要上传到的知识库')
  })

  it('删除需二次确认且写明移入最近删除；200 后从本地列表移除该条、提示保留期并扣减统计', async () => {
    serve(makeDocs(3))
    const { host } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-delete-request"]') as HTMLButtonElement).click()
    await flush()
    const confirm = host.querySelector('[data-testid="knowledge-delete-confirm"]') as HTMLButtonElement
    expect(confirm).not.toBeNull()
    expect(confirm.textContent).toContain('移入最近删除')
    expect(host.textContent).toContain('保留期内可恢复')
    confirm.click()
    await flush()

    const deleteCall = mockedRequest.mock.calls.find((item) => item[0] === 'DELETE')
    expect(deleteCall?.[1]).toBe('knowledge/files/kdoc_0')
    expect(rows(host)).toHaveLength(2)
    expect(host.querySelector('[data-testid="knowledge-files-table"]')?.textContent)
      .not.toContain('note-000.md')
    expect(summary(host)).toContain('共 2 件资料')
    const notice = host.querySelector('[data-testid="knowledge-delete-notice"]')?.textContent || ''
    expect(notice).toContain('移入最近删除')
    expect(notice).toContain('30 天内可恢复')
    expect(notice).not.toContain('不可恢复')
  })

  it('删除 409 library_directory_managed：保留条目并提示目录同步资料不可删', async () => {
    serve(makeDocs(1), () => {
      throw new ApiError(
        'http', 409, '请求失败（HTTP 409）：library_directory_managed',
        undefined, { error: 'library_directory_managed' },
      )
    })
    const { host } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-delete-request"]') as HTMLButtonElement).click()
    await flush()
    ;(host.querySelector('[data-testid="knowledge-delete-confirm"]') as HTMLButtonElement).click()
    await flush()

    expect(rows(host)).toHaveLength(1)
    expect(host.textContent).toContain('目录同步')
    expect(host.querySelector('[data-testid="knowledge-delete-notice"]')).toBeNull()
  })

  it('删除返回 404 视为已删除：本地移除，不报错', async () => {
    serve(makeDocs(2), () => {
      throw new ApiError('http', 404, '请求失败（HTTP 404）')
    })
    const { host } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-delete-request"]') as HTMLButtonElement).click()
    await flush()
    ;(host.querySelector('[data-testid="knowledge-delete-confirm"]') as HTMLButtonElement).click()
    await flush()

    expect(rows(host)).toHaveLength(1)
    expect(host.textContent).not.toContain('note-000.md')
    expect(host.querySelector('[data-testid="knowledge-files-failure"]')).toBeNull()
  })

  it('删除 403 library_readonly：保留条目、提示只读且不重试', async () => {
    serve(makeDocs(1), () => {
      throw new ApiError(
        'http', 403, '请求失败（HTTP 403）：library_readonly',
        undefined, { error: 'library_readonly' },
      )
    })
    const { host } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-delete-request"]') as HTMLButtonElement).click()
    await flush()
    ;(host.querySelector('[data-testid="knowledge-delete-confirm"]') as HTMLButtonElement).click()
    await flush()

    expect(rows(host)).toHaveLength(1)
    expect(host.textContent).toContain('只读库（日记）')
    expect(mockedRequest.mock.calls.filter((item) => item[0] === 'DELETE')).toHaveLength(1)
  })

  it('删除 503 pg_failed：保留条目并提示可重试', async () => {
    serve(makeDocs(1), () => {
      throw new ApiError(
        'http', 503, '请求失败（HTTP 503）：pg_failed',
        undefined, { error: 'pg_failed' },
      )
    })
    const { host } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-delete-request"]') as HTMLButtonElement).click()
    await flush()
    ;(host.querySelector('[data-testid="knowledge-delete-confirm"]') as HTMLButtonElement).click()
    await flush()

    expect(rows(host)).toHaveLength(1)
    expect(host.textContent).toContain('资料还在，请稍后重试')
    // 条目还在，确认按钮仍可再次提交。
    expect(host.querySelector('[data-testid="knowledge-delete-confirm"]')).not.toBeNull()
  })

  it('不调用已下线的旧资料接口（/files、按库 files、restore）', async () => {
    serve(makeDocs(1))
    const { host } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-delete-request"]') as HTMLButtonElement).click()
    await flush()
    ;(host.querySelector('[data-testid="knowledge-delete-confirm"]') as HTMLButtonElement).click()
    await flush()

    expect(paths().length).toBeGreaterThan(0)
    for (const path of paths()) {
      expect(path.startsWith('files')).toBe(false)
      expect(path.startsWith('/files')).toBe(false)
      expect(path).not.toMatch(/^knowledge\/libraries\/[^/]+\/files/)
      expect(path).not.toContain('/restore')
    }
  })

  it('翻页失败时保留已加载页，可重试且不倒退游标', async () => {
    let failNextPage = true
    mockedRequest.mockImplementation(async (_method: string, path: string) => {
      if (!path.startsWith('knowledge/files?')) return {}
      if (path.includes('status=failed')) {
        return { documents: [], count: 0, total: 0, total_bytes: 0, limit: 1, next_cursor: null }
      }
      if (path.includes('cursor=') && failNextPage) {
        failNextPage = false
        throw new Error('网络错误')
      }
      return pageFor(makeDocs(120), path)
    })
    const { host } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-files-show-more"]') as HTMLButtonElement).click()
    await flush()

    expect(rows(host)).toHaveLength(50)
    const failure = host.querySelector('[data-testid="knowledge-files-more-failure"]')
    expect(failure?.textContent).toContain('加载更多失败：网络错误')

    ;(failure?.querySelector('button') as HTMLButtonElement).click()
    await flush()
    expect(rows(host)).toHaveLength(100)
    expect(pageCalls().at(-1) || '').toContain('cursor=50')
  })

  it('列表与翻页请求都带 limit，不保留全量拉取路径', async () => {
    serve(makeDocs(120))
    const { host } = mountTable()
    await flush()

    ;(host.querySelector('[data-testid="knowledge-files-show-more"]') as HTMLButtonElement).click()
    await flush()

    for (const path of paths().filter((item) => item.startsWith('knowledge/files'))) {
      expect(path).toContain('limit=')
      expect(path).not.toBe('knowledge/files')
    }
  })
})
