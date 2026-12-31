import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest, ApiError } from '../src/api/client'
import KnowledgeView from '../src/views/KnowledgeView.vue'

const routeState = vi.hoisted(() => ({ query: {} as Record<string, string> }))

vi.mock('vue-router', () => ({
  RouterLink: { props: ['to'], template: '<a :data-to="to"><slot></slot></a>' },
  useRoute: () => routeState,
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

type Row = Record<string, any>

function indexState(state: string, documents = 0) {
  return {
    state, documents, failed_documents: 0, chunks: documents, vectors: documents,
    missing_vectors: 0,
  }
}

// 后端按 diary → gallery → 名称排序；故意把已退役的 default 塞进假数据，验证前端也不显示它。
function defaultLibraries(): Row[] {
  return [
    {
      library_id: 'default', name: '默认知识库', type: 'text', status: 'active',
      ai_access: true, description: '已退役的默认库',
      updated_at: '2026-12-01T00:00:00Z', revision: 1, index: indexState('ready', 2),
    },
    {
      library_id: 'diary', name: '日记', type: 'text', type_label: '文本', builtin: 'diary',
      source_kind: 'diary', status: 'active', ai_access: true, revision: 1,
      description: '日记原文与索引，只能从日记页操作',
      updated_at: '2026-12-20T00:00:00Z', index: indexState('ready', 10),
      embedding: { inherited: true, display: '跟随全局', space_id: 'vsp_default' },
    },
    {
      library_id: 'gallery', name: '图库', type: 'image', type_label: '图片', builtin: 'gallery',
      source_kind: 'gallery', status: 'active', ai_access: false, revision: 1,
      description: '收藏、相册导入与上传的图片',
      updated_at: '2026-12-19T00:00:00Z', index: indexState('partial', 3),
      embedding: { inherited: true, display: '跟随全局', space_id: 'vsp_default' },
    },
    {
      library_id: 'lib_notes', name: '读书笔记', type: 'text', type_label: '文本',
      source_kind: 'upload', status: 'active', ai_access: false, revision: 1,
      description: '读书摘录与批注',
      updated_at: '2026-12-18T00:00:00Z', index: indexState('empty', 0),
      embedding: { inherited: true, display: '跟随全局', space_id: 'vsp_default' },
    },
  ]
}

function defaultAccess(): { state: string; revision: number; libraries: Row[] } {
  return {
    state: 'ready',
    revision: 3,
    libraries: [
      { library_id: 'diary', name: '日记', ai_access: true },
      { library_id: 'gallery', name: '图库', ai_access: false },
      { library_id: 'lib_notes', name: '读书笔记', ai_access: false },
    ],
  }
}

function defaultSpaces(): Row[] {
  return [
    {
      space_id: 'vsp_default', provider: 'openai', model: 'text-embedding-3-small',
      dimensions: 1536, status: 'active', is_default: true,
    },
    {
      space_id: 'vsp_b', provider: 'openai', model: 'bge-large', dimensions: 1024,
      status: 'ready', is_default: false,
    },
  ]
}

const backend = {
  libraries: [] as Row[],
  createSeq: 0,
  access: null as null | { state: string; revision: number; libraries: Row[] },
  index: {} as Record<string, any>,
  spaces: [] as Row[],
  files: [] as Row[],
  trash: [] as Row[],
  calls: [] as { method: string; path: string; body?: any }[],
  listError: null as null | Error,
  putAccessImpl: null as null | ((id: string, body: any) => any),
  patchImpl: null as null | ((id: string, body: any) => any),
  deleteImpl: null as null | ((id: string) => any),
  rebuildImpl: null as null | ((id: string, body: any) => any),
  createImpl: null as null | ((body: any) => any),
  indexImpl: null as null | ((id: string) => any),
}

function applyEmbedding(row: Row, body: Row): Row {
  if (!('embedding_space_id' in body)) return row
  if (body.embedding_space_id == null) {
    return { ...row, embedding: { inherited: true, display: '跟随全局', space_id: 'vsp_default' } }
  }
  const sid = String(body.embedding_space_id)
  return {
    ...row,
    embedding: {
      inherited: false, override: sid, space_id: sid, display: `${sid}-模型 · 1024 维`,
    },
  }
}

function installBackend(): void {
  mockedRequest.mockImplementation(async (method: string, path: string, body?: any) => {
    backend.calls.push({ method, path, body })
    if (method === 'GET' && path === 'knowledge/access') {
      if (!backend.access) throw new Error('授权记录不可读')
      return backend.access
    }
    if (method === 'PUT' && path.startsWith('knowledge/access/')) {
      const id = decodeURIComponent(path.slice('knowledge/access/'.length))
      if (backend.putAccessImpl) return backend.putAccessImpl(id, body)
      const next = Boolean(body?.ai_access)
      backend.access = {
        ...backend.access!,
        revision: backend.access!.revision + 1,
        libraries: backend.access!.libraries.map((row) => (
          row.library_id === id ? { ...row, ai_access: next } : row)),
      }
      backend.libraries = backend.libraries.map((row) => (
        row.library_id === id ? { ...row, ai_access: next } : row))
      return backend.access
    }
    if (method === 'POST' && path === 'knowledge/libraries') {
      if (backend.createImpl) return backend.createImpl(body)
      backend.createSeq += 1
      const created: Row = {
        library_id: `lib_new_${backend.createSeq}`,
        name: body.name, description: body.description || '',
        type: body.type, type_label: '文本', source_kind: 'upload', status: 'active',
        ai_access: false, revision: 1, updated_at: '2026-12-21T00:00:00Z',
        index: indexState('empty', 0),
      }
      backend.libraries = [...backend.libraries, created]
      return created
    }
    if (method === 'PATCH' && path.startsWith('knowledge/libraries/')) {
      const id = decodeURIComponent(path.slice('knowledge/libraries/'.length))
      if (backend.patchImpl) return backend.patchImpl(id, body)
      const row = backend.libraries.find((item) => item.library_id === id)
      if (!row) throw new ApiError('http', 404, '知识库不存在', undefined, { error: 'library_not_found' })
      // 按库绑定向量模型已下线：非空 embedding_space_id 一律 400；null 清掉遗留绑定
      if (body && 'embedding_space_id' in body && body.embedding_space_id != null) {
        throw new ApiError('http', 400, '按库绑定向量模型已下线', undefined, {
          error: 'embedding_binding_retired',
        })
      }
      const updated = applyEmbedding({ ...row, ...body }, body)
      updated.revision = (Number(row.revision) || 1) + 1
      backend.libraries = backend.libraries.map((item) => (
        item.library_id === id ? updated : item))
      return updated
    }
    if (method === 'DELETE' && path.startsWith('knowledge/libraries/')) {
      const id = decodeURIComponent(path.split('?')[0].slice('knowledge/libraries/'.length))
      if (backend.deleteImpl) return backend.deleteImpl(id)
      backend.libraries = backend.libraries.filter((item) => item.library_id !== id)
      return {
        deleted: true, trash: true, mode: 'trash', restorable: true,
        item_type: 'library', library_id: id, name: '读书笔记', document_count: 2,
        retention_days: 30, expires_at: '2027-01-19T12:00:00Z',
      }
    }
    if (method === 'POST' && /^knowledge\/libraries\/[^/]+\/index\/rebuild$/.test(path)) {
      const id = decodeURIComponent(path.split('/')[2])
      if (backend.rebuildImpl) return backend.rebuildImpl(id, body)
      return { job_id: 'kjob_1', library_id: id, mode: body?.mode || 'missing', state: 'queued', processed: 0, total: 3 }
    }
    if (method === 'GET' && /^knowledge\/libraries\/[^/]+\/index$/.test(path)) {
      const id = decodeURIComponent(path.split('/')[2])
      if (backend.indexImpl) return backend.indexImpl(id)
      return backend.index[id] || indexState('empty', 0)
    }
    if (method === 'POST' && /^knowledge\/libraries\/[^/]+\/trash\/restore$/.test(path)) {
      const id = decodeURIComponent(path.split('/')[2])
      const item = backend.trash.find((row) => row.library_id === id && row.item_type === 'library')
      backend.trash = backend.trash.filter((row) => row !== item)
      backend.libraries = [...backend.libraries, {
        library_id: id, name: item?.library_name || id, type: 'text', type_label: '文本',
        source_kind: 'upload', status: 'active', ai_access: false, revision: 1,
        description: '', updated_at: '2026-12-21T00:00:00Z', index: indexState('empty', 0),
      }]
      return {
        restored: true, item_type: 'library', library_id: id,
        name: item?.library_name || id, ai_access: false,
        documents_restored: item?.document_count || 0,
      }
    }
    if (method === 'GET' && path.startsWith('knowledge/trash')) {
      const search = new URLSearchParams(path.split('?')[1] || '')
      const lib = search.get('library_id')
      const items = lib ? backend.trash.filter((row) => row.library_id === lib) : backend.trash
      return { items, next_cursor: null, count: items.length, retention_days: 30, purged_expired: 0 }
    }
    if (method === 'POST' && /^knowledge\/trash\/[^/]+\/restore$/.test(path)) {
      const docId = decodeURIComponent(path.split('/')[2])
      backend.trash = backend.trash.filter((row) => row.doc_id !== docId)
      return { restored: true, item_type: 'document', doc_id: docId, library_id: 'lib_notes', title: '' }
    }
    if (method === 'DELETE' && path.startsWith('knowledge/files/')) {
      const docId = decodeURIComponent(path.slice('knowledge/files/'.length))
      const doc = backend.files.find((row) => row.doc_id === docId)
      backend.files = backend.files.filter((row) => row.doc_id !== docId)
      const lib = doc?.library_id || 'notes'
      const libRow = backend.libraries.find((row) => row.library_id === lib)
      backend.trash = [...backend.trash, {
        trash_id: `tr_${docId}`, item_type: 'document', library_id: lib,
        library_name: libRow?.name || lib, filename: doc?.filename || docId,
        doc_id: docId, size: doc?.size || 0, asset_id: null, trash_path: null,
        deleted_at: '2026-12-21T12:00:00Z', expires_at: '2027-01-20T12:00:00Z',
        days_remaining: 30, retention_days: 30,
      }]
      return {
        deleted: true, trash: true, doc_id: docId, library_id: lib,
        item_type: 'document', retention_days: 30,
        expires_at: '2027-01-20T12:00:00Z', status: 'ok',
      }
    }
    if (method === 'GET' && path.startsWith('knowledge/files')) {
      const search = new URLSearchParams(path.split('?')[1] || '')
      const lib = search.get('library_id')
      const status = search.get('status')
      let rows = backend.files
      if (lib) rows = rows.filter((row) => row.library_id === lib)
      if (status) rows = rows.filter((row) => row.status === status)
      const limit = Number(search.get('limit') || '50')
      const slice = rows.slice(0, limit)
      return {
        documents: slice, count: slice.length, total: rows.length,
        total_bytes: rows.reduce((sum, row) => sum + Number(row.size || 0), 0),
        limit, next_cursor: null,
      }
    }
    if (method === 'GET' && path.startsWith('knowledge/embeddings/spaces')) {
      return { spaces: backend.spaces }
    }
    if (method === 'GET' && path.startsWith('knowledge/libraries')) {
      if (backend.listError) throw backend.listError
      return { default_library_id: null, libraries: backend.libraries, count: backend.libraries.length }
    }
    throw new Error(`unexpected request: ${method} ${path}`)
  })
}

function resetBackend(): void {
  backend.libraries = defaultLibraries()
  backend.access = defaultAccess()
  backend.index = {
    diary: indexState('ready', 10),
    gallery: indexState('partial', 3),
    lib_notes: indexState('empty', 0),
  }
  backend.spaces = defaultSpaces()
  backend.files = []
  backend.trash = []
  backend.createSeq = 0
  backend.calls = []
  backend.listError = null
  backend.putAccessImpl = null
  backend.patchImpl = null
  backend.deleteImpl = null
  backend.rebuildImpl = null
  backend.createImpl = null
  backend.indexImpl = null
  installBackend()
}

const apps: Array<ReturnType<typeof createApp>> = []

function mountView(): { host: HTMLElement; vm: any; app: ReturnType<typeof createApp> } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(KnowledgeView)
  const vm = app.mount(host)
  apps.push(app)
  return { host, vm, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

function rowIds(host: HTMLElement): string[] {
  return Array.from(host.querySelectorAll<HTMLElement>('[data-testid="knowledge-library-row"]'))
    .map((row) => row.getAttribute('data-library-id') || '')
}

function detailText(host: HTMLElement): string {
  return host.querySelector('[data-testid="knowledge-library-detail"]')?.textContent || ''
}

function el<T extends HTMLElement = HTMLElement>(host: HTMLElement, testid: string): T {
  const node = host.querySelector<T>(`[data-testid="${testid}"]`)
  if (!node) throw new Error(`element ${testid} not found`)
  return node
}

function maybe<T extends HTMLElement = HTMLElement>(host: HTMLElement, testid: string): T | null {
  return host.querySelector<T>(`[data-testid="${testid}"]`)
}

function clickRow(host: HTMLElement, libraryId: string): void {
  const row = host.querySelector<HTMLElement>(
    `[data-testid="knowledge-library-row"][data-library-id="${libraryId}"]`)
  if (!row) throw new Error(`row ${libraryId} not found`)
  row.click()
}

function setValue(input: HTMLInputElement | HTMLSelectElement, value: string): void {
  input.value = value
  input.dispatchEvent(new Event('input'))
  input.dispatchEvent(new Event('change'))
}

function callsTo(method: string, prefix: string): { method: string; path: string; body?: any }[] {
  return backend.calls.filter((call) => call.method === method && call.path.startsWith(prefix))
}

beforeEach(() => {
  mockedRequest.mockReset()
  routeState.query = {}
  resetBackend()
})

afterEach(() => {
  for (const app of apps.splice(0)) app.unmount()
  document.body.innerHTML = ''
  vi.useRealTimers()
})

describe('KnowledgeView 骨架', () => {
  it('列出内置两库与自建库，不显示已退役的 default，默认选中日记', async () => {
    const { host } = mountView()
    await flush()

    expect(rowIds(host)).toEqual(['diary', 'gallery', 'lib_notes'])
    expect(host.textContent).not.toContain('默认知识库')

    const rows = Array.from(host.querySelectorAll<HTMLElement>('[data-testid="knowledge-library-row"]'))
    expect(rows[0].querySelector('[data-testid="knowledge-library-builtin-badge"]')).not.toBeNull()
    expect(rows[0].textContent).toContain('内置')
    expect(rows[0].textContent).toContain('文本 · 已整理好')
    expect(rows[1].textContent).toContain('图片 · 部分待整理')
    expect(rows[2].textContent).not.toContain('内置')
    expect(rows[2].textContent).toContain('文本 · 还没有资料')

    const detail = detailText(host)
    expect(detail).toContain('日记')
    expect(detail).not.toContain('diary')
    expect(detail).toContain('日记原文与索引')
    expect(detail).toContain('AI 可以读这个库')
    expect(detail).toContain('2026-12-20')
    expect(host.querySelector('[data-testid="knowledge-diary-link"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="knowledge-gallery-link"]')).toBeNull()
  })

  it('点击左栏切换右栏详情：图库显示 AI 看不到与进入图库链接', async () => {
    const { host } = mountView()
    await flush()

    clickRow(host, 'gallery')
    await flush()

    const detail = detailText(host)
    expect(detail).toContain('图库')
    expect(detail).toContain('收藏、相册导入与上传的图片')
    expect(detail).toContain('AI 看不到这个库')
    expect(host.querySelector('[data-testid="knowledge-gallery-link"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="knowledge-diary-link"]')).toBeNull()

    clickRow(host, 'lib_notes')
    await flush()
    const notes = detailText(host)
    expect(notes).toContain('读书笔记')
    expect(notes).toContain('读书摘录与批注')
    expect(host.querySelector('[data-testid="knowledge-gallery-link"]')).toBeNull()
  })

  it('?library=gallery 预选图库；default / 未知值回落第一个非归档可见库', async () => {
    routeState.query = { library: 'gallery' }
    const first = mountView()
    await flush()
    expect(detailText(first.host)).toContain('图库')
    document.body.innerHTML = ''

    routeState.query = { library: 'default' }
    const second = mountView()
    await flush()
    expect(rowIds(second.host)).toEqual(['diary', 'gallery', 'lib_notes'])
    expect(detailText(second.host)).toContain('日记原文与索引')
    document.body.innerHTML = ''

    routeState.query = { library: 'ghost' }
    const third = mountView()
    await flush()
    expect(detailText(third.host)).toContain('日记原文与索引')
  })

  it('列表读取失败显示错误与重试，不拿空清单冒充成功；重试成功后显示真实库', async () => {
    backend.listError = new Error('后端不可达')
    const { host } = mountView()
    await flush()

    expect(host.querySelector('[data-testid="error-banner"]')?.textContent).toContain('后端不可达')
    expect(host.querySelector('[data-testid="knowledge-layout"]')).toBeNull()
    expect(host.querySelector('[data-testid="knowledge-library-empty"]')).toBeNull()

    backend.listError = null
    ;(host.querySelector('[data-testid="knowledge-view-retry"]') as HTMLButtonElement).click()
    await flush()

    expect(host.textContent).not.toContain('后端不可达')
    expect(rowIds(host)).toEqual(['diary', 'gallery', 'lib_notes'])
  })
})

describe('KnowledgeView AI 访问授权', () => {
  it('授权记录 pending / unavailable 时禁用全部开关并给出区分说明', async () => {
    backend.access = { state: 'pending', revision: 0, libraries: [] }
    const pending = mountView()
    await flush()
    const pendingBanner = pending.host.querySelector('[data-testid="knowledge-access-unready"]')
    expect(pendingBanner?.textContent).toContain('还在准备中')
    expect(pendingBanner?.textContent).not.toContain('library_access.json')
    expect((el(pending.host, 'knowledge-row-access-diary') as HTMLButtonElement).disabled).toBe(true)
    expect((el(pending.host, 'library-ai-access') as HTMLButtonElement).disabled).toBe(true)
    expect(pending.host.querySelector('[data-testid="knowledge-access-summary"]')).toBeNull()

    document.body.innerHTML = ''
    backend.access = { state: 'unavailable', revision: 0, libraries: [] }
    const unavailable = mountView()
    await flush()
    const banner = unavailable.host.querySelector('[data-testid="knowledge-access-unready"]')
    expect(banner?.textContent).toContain('暂时读不到')
    expect(banner?.textContent).not.toContain('library_access.json')
    expect((el(unavailable.host, 'knowledge-row-access-diary') as HTMLButtonElement).disabled).toBe(true)
    expect((el(unavailable.host, 'library-ai-access') as HTMLButtonElement).disabled).toBe(true)
  })

  it('行内小开关切换带当前 expected_revision，成功后可继续切换且不触发行选中', async () => {
    const { host } = mountView()
    await flush()
    expect(el(host, 'knowledge-access-summary').textContent).toContain('AI 已开启 1 / 3 个库')

    // 选中仍是日记（默认第一项）；切图库的行内开关不得把右栏切走。
    ;(el(host, 'knowledge-row-access-gallery') as HTMLButtonElement).click()
    await flush()

    const firstPut = callsTo('PUT', 'knowledge/access/')[0]
    expect(firstPut.path).toBe('knowledge/access/gallery')
    expect(firstPut.body).toEqual({ ai_access: true, expected_revision: 3 })
    expect(detailText(host)).toContain('日记原文与索引')
    expect((el(host, 'knowledge-row-access-gallery') as HTMLButtonElement).getAttribute('aria-checked'))
      .toBe('true')
    expect(el(host, 'knowledge-access-summary').textContent).toContain('AI 已开启 2 / 3 个库')

    // 第二次切换用服务端返回的新 revision。
    clickRow(host, 'gallery')
    await flush()
    ;(el(host, 'library-ai-access') as HTMLButtonElement).click()
    await flush()
    const puts = callsTo('PUT', 'knowledge/access/')
    expect(puts).toHaveLength(2)
    expect(puts[1].body).toEqual({ ai_access: false, expected_revision: 4 })
    expect(el(host, 'library-ai-access-label').textContent).toContain('AI 看不到这个库')
  })

  it('AI 开关 409 冲突时重新拉取授权视图并提示重试', async () => {
    backend.putAccessImpl = () => {
      backend.access = { ...backend.access!, revision: 9 }
      throw new ApiError('http', 409, '请求失败（HTTP 409）', undefined,
        { error: 'library_access_revision_conflict', current_revision: 9 })
    }
    const { host } = mountView()
    await flush()
    const getsBefore = callsTo('GET', 'knowledge/access').length

    ;(el(host, 'knowledge-row-access-gallery') as HTMLButtonElement).click()
    await flush()

    expect(host.textContent).toContain('授权状态已被其他地方修改，请确认后重试')
    expect(callsTo('GET', 'knowledge/access').length).toBeGreaterThan(getsBefore)
  })
})

describe('KnowledgeView 库管理', () => {
  it('日记与图库都能改简介：内置库只提交 description，名称/类型锁定，无删库按钮', async () => {
    const { host } = mountView()
    await flush()

    // 日记（内置只读名称/类型，无重建/删除）
    expect(maybe(host, 'library-delete')).toBeNull()
    expect(maybe(host, 'library-rebuild')).toBeNull()
    expect(maybe(host, 'library-diary-index-hint')).not.toBeNull()
    el(host, 'library-edit').click()
    await flush()
    expect((el(host, 'library-edit-name') as HTMLInputElement).disabled).toBe(true)
    expect((el(host, 'library-edit-type') as HTMLSelectElement).disabled).toBe(true)
    setValue(el<HTMLInputElement>(host, 'library-edit-description'), '每天写下的日记与想法')
    el(host, 'library-edit-save').click()
    await flush()

    const diaryPatch = callsTo('PATCH', 'knowledge/libraries/')[0]
    expect(diaryPatch.path).toBe('knowledge/libraries/diary')
    expect(diaryPatch.body).toEqual({ description: '每天写下的日记与想法', expected_revision: 1 })
    expect('name' in diaryPatch.body).toBe(false)
    expect('type' in diaryPatch.body).toBe(false)
    expect(detailText(host)).toContain('每天写下的日记与想法')

    // 图库
    clickRow(host, 'gallery')
    await flush()
    expect(maybe(host, 'library-rebuild')).not.toBeNull()
    expect(maybe(host, 'library-delete')).toBeNull()
    el(host, 'library-edit').click()
    await flush()
    expect((el(host, 'library-edit-name') as HTMLInputElement).disabled).toBe(true)
    expect((el(host, 'library-edit-type') as HTMLSelectElement).disabled).toBe(true)
    setValue(el<HTMLInputElement>(host, 'library-edit-description'), '收藏与相册导入的照片')
    el(host, 'library-edit-save').click()
    await flush()

    const galleryPatch = callsTo('PATCH', 'knowledge/libraries/').at(-1)!
    expect(galleryPatch.path).toBe('knowledge/libraries/gallery')
    expect(galleryPatch.body).toEqual({ description: '收藏与相册导入的照片', expected_revision: 1 })
  })

  it('目录同步库无删除按钮并提示由源目录管理；库名一律用 listLibraries 的名字', async () => {
    backend.libraries = [
      ...defaultLibraries(),
      {
        library_id: 'lib_dir', name: '目录库', type: 'text', source_kind: 'directory',
        status: 'active', ai_access: false, description: '目录同步来的资料',
        updated_at: '2026-12-10T00:00:00Z', revision: 2, index: indexState('ready', 4),
      },
    ]
    backend.access!.libraries.push({ library_id: 'lib_dir', name: '授权目录里的旧名字', ai_access: false })
    const { host } = mountView()
    await flush()

    expect((el(host, 'knowledge-row-access-lib_dir') as HTMLButtonElement).getAttribute('aria-label'))
      .toContain('目录库')
    clickRow(host, 'lib_dir')
    await flush()
    const detail = detailText(host)
    expect(detail).toContain('目录库')
    expect(detail).not.toContain('授权目录里的旧名字')
    expect(maybe(host, 'library-delete')).toBeNull()
    expect(el(host, 'library-directory-hint').textContent).toContain('目录同步的库由源目录管理')
  })

  it('合成目录库（没有库表行）隐藏编辑入口并提示暂不支持改简介', async () => {
    backend.libraries = [
      ...defaultLibraries(),
      {
        library_id: 'lib_syn', name: '配置库', type: 'text', source_kind: 'directory',
        status: 'active', ai_access: false, description: '', updated_at: null, revision: 0,
        index: indexState('empty', 0),
      },
    ]
    const { host } = mountView()
    await flush()
    clickRow(host, 'lib_syn')
    await flush()
    expect(maybe(host, 'library-edit')).toBeNull()
    expect(maybe(host, 'library-synthetic-hint')?.textContent).toContain('暂不支持在这里改简介')
  })

  it('新建知识库：默认不授权不调授权接口；勾选时开启并选中新库；开启失败不回滚只告警', async () => {
    const { host } = mountView()
    await flush()

    // 1) 默认不勾
    el(host, 'library-create-open').click()
    await flush()
    setValue(el(host, 'library-create-form').querySelector('input:not([type])') as HTMLInputElement, '周报')
    el(host, 'library-create-submit').click()
    await flush()
    expect(callsTo('POST', 'knowledge/libraries')[0].body).toMatchObject({ name: '周报', type: 'text' })
    expect(callsTo('PUT', 'knowledge/access/')).toHaveLength(0)
    expect(rowIds(host)).toContain('lib_new_1')
    expect(detailText(host)).toContain('周报')

    // 2) 勾选 AI 访问：开启成功
    el(host, 'library-create-open').click()
    await flush()
    setValue(el(host, 'library-create-form').querySelector('input:not([type])') as HTMLInputElement, '月报')
    const checkbox = el<HTMLInputElement>(host, 'library-create-ai-access')
    checkbox.checked = true
    checkbox.dispatchEvent(new Event('change'))
    await flush()
    el(host, 'library-create-submit').click()
    await flush()
    const put = callsTo('PUT', 'knowledge/access/')[0]
    expect(put.path).toBe('knowledge/access/lib_new_2')
    expect(put.body).toEqual({ ai_access: true, expected_revision: 3 })
    expect(el(host, 'knowledge-notice').textContent).toContain('AI 可以读这个库')

    // 3) 开启失败：库保留、告警不回滚
    backend.putAccessImpl = () => {
      throw new ApiError('http', 503, '请求失败（HTTP 503）', undefined, { error: 'library_access_unavailable' })
    }
    el(host, 'library-create-open').click()
    await flush()
    setValue(el(host, 'library-create-form').querySelector('input:not([type])') as HTMLInputElement, '年报')
    const checkbox2 = el<HTMLInputElement>(host, 'library-create-ai-access')
    checkbox2.checked = true
    checkbox2.dispatchEvent(new Event('change'))
    await flush()
    el(host, 'library-create-submit').click()
    await flush()
    expect(rowIds(host)).toContain('lib_new_3')
    expect(el(host, 'knowledge-notice').textContent).toContain('没能开启 AI 访问')
    expect(el(host, 'knowledge-notice').className).toContain('warn')
  })

  it('自建库改名/空库改类型、非空库提示、409 冲突刷新', async () => {
    const { host } = mountView()
    await flush()
    clickRow(host, 'lib_notes')
    await flush()

    // 空库：改名 + 改类型都带上
    el(host, 'library-edit').click()
    await flush()
    setValue(el<HTMLInputElement>(host, 'library-edit-name'), '我的笔记')
    setValue(el<HTMLSelectElement>(host, 'library-edit-type'), 'mixed')
    el(host, 'library-edit-save').click()
    await flush()
    const patch = callsTo('PATCH', 'knowledge/libraries/')[0]
    expect(patch.path).toBe('knowledge/libraries/lib_notes')
    expect(patch.body).toEqual({
      name: '我的笔记', description: '读书摘录与批注', type: 'mixed', expected_revision: 1,
    })
    expect(rowIds(host)).toEqual(['diary', 'gallery', 'lib_notes'])
    expect(host.textContent).toContain('我的笔记')

    // 非空库：提示先移空（后台索引状态）
    backend.index.lib_notes = indexState('ready', 2)
    clickRow(host, 'diary')
    await flush()
    clickRow(host, 'lib_notes')
    await flush()
    el(host, 'library-edit').click()
    await flush()
    expect(el(host, 'library-edit-form').textContent).toContain('改类型需要先把资料移空')

    // 409 revision 冲突：关编辑态、刷新列表并提示
    backend.patchImpl = () => {
      throw new ApiError('http', 409, '请求失败（HTTP 409）', undefined,
        { error: 'library_revision_conflict' })
    }
    const getsBefore = callsTo('GET', 'knowledge/libraries').length
    el(host, 'library-edit-save').click()
    await flush()
    expect(maybe(host, 'library-edit-form')).toBeNull()
    expect(host.textContent).toContain('刚被别处改过')
    expect(callsTo('GET', 'knowledge/libraries').length).toBeGreaterThan(getsBefore)
  })

  it('删自建库需二次确认：DELETE 带 confirm、提示保留天数并切走选中', async () => {
    const { host } = mountView()
    await flush()
    clickRow(host, 'lib_notes')
    await flush()

    el(host, 'library-delete').click()
    await flush()
    expect(callsTo('DELETE', 'knowledge/libraries/')).toHaveLength(0)
    expect(el(host, 'knowledge-library-detail').textContent).toContain('移入最近删除')
    el(host, 'library-delete-confirm').click()
    await flush()

    const del = callsTo('DELETE', 'knowledge/libraries/')[0]
    expect(del.path).toBe('knowledge/libraries/lib_notes?confirm=lib_notes')
    const notice = el(host, 'knowledge-notice').textContent
    expect(notice).toContain('已将「读书笔记」移入最近删除')
    expect(notice).toContain('30 天')
    expect(notice).toContain('2027-01-19')
    expect(rowIds(host)).toEqual(['diary', 'gallery'])
    expect(detailText(host)).toContain('日记原文与索引')
  })

  it('删库时服务端返回 404：视为已被删除，刷新列表并提示', async () => {
    backend.deleteImpl = (id: string) => {
      backend.libraries = backend.libraries.filter((row) => row.library_id !== id)
      throw new ApiError('http', 404, '请求失败（HTTP 404）：library_not_found', undefined,
        { error: 'library_not_found' })
    }
    const { host } = mountView()
    await flush()
    clickRow(host, 'lib_notes')
    await flush()
    el(host, 'library-delete').click()
    await flush()
    el(host, 'library-delete-confirm').click()
    await flush()
    expect(rowIds(host)).toEqual(['diary', 'gallery'])
    expect(el(host, 'knowledge-notice').textContent).toContain('已经不存在')
  })

  it('向量模型只读展示（来自配置文件，按库绑定已下线）：没有下拉，也不向库接口发 embedding_space_id', async () => {
    const { host, vm } = mountView()
    await flush()
    clickRow(host, 'lib_notes')
    await flush()

    expect(host.querySelector('[data-testid="library-embedding-select"]')).toBeNull()
    expect(el(host, 'library-embedding').textContent).toContain('models.yaml 的 roles.embedding')
    expect(el(host, 'library-embedding-state').textContent).toContain('跟随全局')
    expect(callsTo('PATCH', 'knowledge/libraries/')).toHaveLength(0)

    // 遗留的单独指定值：如实显示并说明实际仍用全局模型
    backend.libraries = backend.libraries.map((row) => (
      row.library_id === 'diary'
        ? { ...row, embedding: { inherited: false, override: 'vsp_b', space_id: 'vsp_b', model: 'bge-large', dimensions: 1024, display: 'bge-large · 1024 维', requires_rebuild: true } }
        : row))
    await vm.reload()
    await flush()
    clickRow(host, 'diary')
    await flush()
    expect(el(host, 'library-embedding-state').textContent).toContain('bge-large · 1024 维')
    expect(el(host, 'library-embedding-state').textContent).toContain('遗留的单独指定值')
    expect(el(host, 'library-embedding-rebuild-hint').textContent)
      .toContain('日记会在下次保存时自动按当前向量模型重新整理')
    expect(host.querySelector('[data-testid="library-embedding-select"]')).toBeNull()
  })

  it('重建索引需二次确认并按所选模式提交', async () => {
    const { host } = mountView()
    await flush()
    clickRow(host, 'gallery')
    await flush()

    el(host, 'library-rebuild').click()
    await flush()
    expect(callsTo('POST', 'knowledge/libraries/gallery/index/rebuild')).toHaveLength(0)
    setValue(el<HTMLSelectElement>(host, 'library-rebuild-mode'), 'full')
    el(host, 'library-rebuild-confirm').click()
    await flush()
    const post = callsTo('POST', 'knowledge/libraries/gallery/index/rebuild')[0]
    expect(post.body).toEqual({ mode: 'full' })
    expect(el(host, 'knowledge-notice').textContent).toContain('全部重新整理')
  })

  it('重建超过 60 秒仍持续轮询直到结束；完成后停止轮询', async () => {
    vi.useFakeTimers()
    let jobState = 'running'
    backend.rebuildImpl = () => ({
      job_id: 'kjob_9', library_id: 'gallery', mode: 'missing', state: 'queued', processed: 0, total: 5,
    })
    backend.indexImpl = (id: string) => {
      if (id !== 'gallery') return indexState('empty', 0)
      return {
        ...indexState(jobState === 'ready' ? 'ready' : 'indexing', 3),
        job: { job_id: 'kjob_9', library_id: 'gallery', mode: 'missing', state: jobState, processed: 1, total: 5 },
      }
    }
    const { host } = mountView()
    await flush()
    clickRow(host, 'gallery')
    await flush()
    el(host, 'library-rebuild').click()
    await flush()
    el(host, 'library-rebuild-confirm').click()
    await flush()

    const indexCalls = () => backend.calls.filter(
      (call) => call.method === 'GET' && /^knowledge\/libraries\/[^/]+\/index$/.test(call.path)).length
    const before = indexCalls()
    // 60 秒（100 次 * 600ms）仍处于 running：必须持续轮询。
    for (let i = 0; i < 100; i += 1) {
      await vi.advanceTimersByTimeAsync(600)
      await flush()
    }
    const during = indexCalls()
    expect(during - before).toBeGreaterThanOrEqual(100)

    jobState = 'ready'
    await vi.advanceTimersByTimeAsync(600)
    await flush()
    await vi.advanceTimersByTimeAsync(600)
    await flush()
    const settled = indexCalls()
    await vi.advanceTimersByTimeAsync(6000)
    await flush()
    expect(indexCalls()).toBe(settled)
  })

  it('卸载后停止轮询；在途响应迟到也不再写状态或安排下一次轮询', async () => {
    vi.useFakeTimers()
    let release: ((value: any) => void) | null = null
    let hang = false
    backend.rebuildImpl = () => ({
      job_id: 'kjob_10', library_id: 'gallery', mode: 'missing', state: 'queued', processed: 0, total: 5,
    })
    backend.indexImpl = (id: string) => {
      if (id !== 'gallery') return indexState('empty', 0)
      const running = {
        ...indexState('indexing', 3),
        job: { job_id: 'kjob_10', library_id: 'gallery', mode: 'missing', state: 'running', processed: 1, total: 5 },
      }
      if (hang) {
        return new Promise((resolve) => { release = resolve })
      }
      return running
    }
    const { host, app } = mountView()
    await flush()
    clickRow(host, 'gallery')
    await flush()
    el(host, 'library-rebuild').click()
    await flush()
    el(host, 'library-rebuild-confirm').click()
    await flush()
    await vi.advanceTimersByTimeAsync(600)
    await flush()

    hang = true
    await vi.advanceTimersByTimeAsync(600)
    await flush()
    expect(release).not.toBeNull()

    const indexCalls = () => backend.calls.filter(
      (call) => call.method === 'GET' && /^knowledge\/libraries\/[^/]+\/index$/.test(call.path)).length
    app.unmount()
    apps.splice(apps.indexOf(app), 1)
    const afterUnmount = indexCalls()
    // 迟到的在途响应带着 running 作业回来：不得再安排下一次轮询（也不得写状态）。
    release!({
      ...indexState('indexing', 3),
      job: { job_id: 'kjob_10', library_id: 'gallery', mode: 'missing', state: 'running', processed: 1, total: 5 },
    })
    await flush()
    await vi.advanceTimersByTimeAsync(6000)
    await flush()
    expect(indexCalls()).toBe(afterUnmount)
  })
})


describe('KnowledgeView 资料区与最近删除', () => {
  it('日记/图库只显示数量摘要与跳转链接，不挂上传；自建库显示单库资料表（无筛选/归属下拉）', async () => {
    backend.files = [{
      doc_id: 'kdoc_1', filename: '笔记.md', library_id: 'lib_notes', status: 'ready',
      chunk_count: 2, size: 64, ext: 'md', created_at: '2026-12-18T00:00:00Z',
    }]
    const { host } = mountView()
    await flush()

    expect(el(host, 'library-diary-summary').textContent).toContain('已收录 10 篇日记')
    expect(host.textContent).toContain('日记正文只在日记页创建、修改和删除')
    expect(maybe(host, 'knowledge-diary-link')).not.toBeNull()
    expect(maybe(host, 'knowledge-file-input')).toBeNull()
    expect(callsTo('GET', 'knowledge/files')).toHaveLength(0)

    clickRow(host, 'gallery')
    await flush()
    expect(el(host, 'library-gallery-summary').textContent).toContain('已收录 3 张照片')
    expect(maybe(host, 'knowledge-gallery-link')).not.toBeNull()
    expect(maybe(host, 'knowledge-file-input')).toBeNull()
    expect(maybe(host, 'knowledge-files-owner')).toBeNull()

    clickRow(host, 'lib_notes')
    await flush()
    expect(el(host, 'knowledge-file-input')).not.toBeNull()
    expect(maybe(host, 'knowledge-list-library-filter')).toBeNull()
    expect(maybe(host, 'knowledge-library-select')).toBeNull()
    expect(el(host, 'knowledge-files-owner').textContent).toContain('上传到：读书笔记')
    const filesCall = callsTo('GET', 'knowledge/files').find((call) => !call.path.includes('status=failed'))
    expect(filesCall?.path).toContain('library_id=lib_notes')
    expect(host.textContent).toContain('笔记.md')
  })

  it('摘要数据缺失时不拿 0 冒充数量', async () => {
    backend.indexImpl = () => ({ ...indexState('error', 0), documents: undefined })
    const { host } = mountView()
    await flush()
    const summary = el(host, 'library-diary-summary').textContent
    expect(summary).toContain('暂时读取不到')
    expect(summary).not.toContain('已收录')
  })

  it('左栏底部「最近删除」显示统一回收站；恢复已删自建库后左栏立即出现该库', async () => {
    backend.trash = [{
      trash_id: 'tr_lib_1', item_type: 'library', library_id: 'lib_old',
      library_name: '旧项目', filename: '旧项目', doc_id: null,
      size: 0, document_count: 1, asset_id: null, trash_path: null,
      deleted_at: '2026-12-20T12:00:00Z', expires_at: '2027-01-19T12:00:00Z',
      days_remaining: 30, retention_days: 30,
    }]
    const { host } = mountView()
    await flush()

    el(host, 'library-trash-entry').click()
    await flush()
    expect(el(host, 'knowledge-trash-card')).not.toBeNull()
    expect(host.textContent).toContain('旧项目')
    expect(host.querySelector('.library-row.active')).toBeNull()

    const listGetsBefore = callsTo('GET', 'knowledge/libraries').length
    ;(el(host, 'trash-restore') as HTMLButtonElement).click()
    await flush()

    expect(callsTo('GET', 'knowledge/libraries').length).toBeGreaterThan(listGetsBefore)
    expect(rowIds(host)).toContain('lib_old')
    expect(host.textContent).toContain('旧项目')
    expect(el(host, 'knowledge-trash-card')).not.toBeNull()
  })

  it('右栏删除一份资料后，切到最近删除能看到对应条目', async () => {
    backend.files = [{
      doc_id: 'kdoc_1', filename: '笔记.md', library_id: 'lib_notes', status: 'ready',
      chunk_count: 2, size: 64, ext: 'md', created_at: '2026-12-18T00:00:00Z',
    }]
    const { host } = mountView()
    await flush()
    clickRow(host, 'lib_notes')
    await flush()
    expect(host.textContent).toContain('笔记.md')

    ;(el(host, 'knowledge-delete-request') as HTMLButtonElement).click()
    await flush()
    ;(el(host, 'knowledge-delete-confirm') as HTMLButtonElement).click()
    await flush()
    expect(host.querySelectorAll('[data-testid="knowledge-file-input"]')).toHaveLength(1)
    expect(host.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr')).toHaveLength(0)

    el(host, 'library-trash-entry').click()
    await flush()
    expect(el(host, 'knowledge-trash-card').textContent).toContain('笔记.md')
  })
})
