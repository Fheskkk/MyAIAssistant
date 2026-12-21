import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as knowledgeApi from '../src/api/knowledge'
import type { KnowledgeLibrary } from '../src/api/knowledge'
import { ApiError } from '../src/api/client'
import KnowledgeLibrariesCard from '../src/views/settings/KnowledgeLibrariesCard.vue'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return { ...actual, apiRequest: vi.fn() }
})

vi.mock('../src/api/knowledge', async () => {
  const actual = await vi.importActual<typeof import('../src/api/knowledge')>('../src/api/knowledge')
  return {
    ...actual,
    listLibraries: vi.fn(),
    listEmbeddingSpaces: vi.fn(),
    getLibraryIndex: vi.fn(),
    createLibrary: vi.fn(),
    updateLibrary: vi.fn(),
    setLibraryAccess: vi.fn(),
    deleteLibrary: vi.fn(),
    rebuildLibraryIndex: vi.fn(),
  }
})

const api = vi.mocked(knowledgeApi)

const DEFAULT_LIB: KnowledgeLibrary = {
  library_id: 'default',
  name: '默认知识库',
  type: 'mixed',
  type_label: '混合',
  builtin: 'default',
  source_kind: 'upload',
  status: 'active',
  ai_access: true,
  revision: 4,
  updated_at: '2026-12-01T00:00:00Z',
  embedding: { inherited: true, display: '跟随全局', space_id: 'sp_1' },
  index: {
    state: 'ready',
    documents: 3,
    failed_documents: 0,
    chunks: 8,
    vectors: 8,
    missing_vectors: 0,
  },
}

const DIARY_LIB: KnowledgeLibrary = {
  library_id: 'diary',
  name: '日记',
  type: 'text',
  builtin: 'diary',
  source_kind: 'diary',
  status: 'active',
  // 内置日记库默认授权（后端 access 默认：图库以外都授权）；可手动关闭。
  ai_access: true,
  revision: 1,
  index: {
    state: 'partial',
    documents: 12,
    failed_documents: 0,
    chunks: 40,
    vectors: 30,
    missing_vectors: 10,
  },
}

const GALLERY_LIB: KnowledgeLibrary = {
  library_id: 'gallery',
  name: '图库',
  type: 'image',
  builtin: 'gallery',
  source_kind: 'gallery',
  status: 'active',
  // 图库默认保持关闭（不改默认值）。
  ai_access: false,
  revision: 1,
  index: {
    state: 'ready',
    documents: 6,
    failed_documents: 0,
    chunks: 6,
    vectors: 6,
    missing_vectors: 0,
  },
}

const NOTES_LIB: KnowledgeLibrary = {
  library_id: 'lib_abc',
  name: '读书笔记',
  description: '读书摘录',
  type: 'text',
  builtin: null,
  source_kind: 'upload',
  status: 'active',
  ai_access: false,
  revision: 2,
  index: {
    state: 'empty',
    documents: 0,
    failed_documents: 0,
    chunks: 0,
    vectors: 0,
    missing_vectors: 0,
  },
}

const ARCHIVED_LIB: KnowledgeLibrary = {
  library_id: 'lib_gone',
  name: '旧库',
  type: 'text',
  builtin: null,
  source_kind: 'upload',
  status: 'archived',
  ai_access: false,
  revision: 5,
}

function mount(
  handlers: Record<string, unknown> = {},
): { host: HTMLElement; vm: any; app: ReturnType<typeof createApp> } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(KnowledgeLibrariesCard, handlers)
  const vm = app.mount(host)
  return { host, vm, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

const EMBEDDING_SPACES = {
  default_space_id: 'sp_1',
  active_space_id: 'sp_1',
  spaces: [
    {
      space_id: 'sp_1',
      provider: 'openai',
      model: 'bge-large',
      dimensions: 1536,
      status: 'active',
      is_default: true,
      libraries: [],
      library_count: 0,
    },
    {
      space_id: 'sp_2',
      provider: 'openai',
      model: 'fake-16',
      dimensions: 16,
      status: 'ready',
      is_default: false,
      libraries: [],
      library_count: 0,
    },
    {
      space_id: 'sp_3',
      provider: 'openai',
      model: 'broken-model',
      dimensions: 8,
      status: 'failed',
      is_default: false,
      libraries: [],
      library_count: 0,
    },
  ],
}

function seed(libraries: KnowledgeLibrary[] = [DEFAULT_LIB, DIARY_LIB, NOTES_LIB]): void {
  api.listEmbeddingSpaces.mockResolvedValue(EMBEDDING_SPACES)
  api.listLibraries.mockResolvedValue({
    default_library_id: 'default',
    libraries,
    count: libraries.length,
  })
  api.getLibraryIndex.mockImplementation(async (libraryId: string) => {
    const row = libraries.find((item) => item.library_id === libraryId)
    return row?.index ?? {
      state: 'empty',
      documents: 0,
      failed_documents: 0,
      chunks: 0,
      vectors: 0,
      missing_vectors: 0,
    }
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  seed()
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('知识库管理卡', () => {
  it('列出内置三库与自建库，并显示类型/索引/AI 访问', async () => {
    const { host } = mount()
    await flush()

    expect(api.listLibraries).toHaveBeenCalledWith({ includeIndex: true })
    expect(host.textContent).toContain('默认知识库')
    expect(host.textContent).toContain('日记')
    expect(host.textContent).toContain('读书笔记')
    expect(host.textContent).toContain('已就绪')
    expect(host.textContent).toContain('AI 可以读')
    expect(host.textContent).toContain('AI 看不到')
  })

  it('内置库不可删除、日记库只读（无编辑入口、无重建入口）', async () => {
    const { host } = mount()
    await flush()

    const diaryRow = host.querySelector('[data-library-id="diary"]') as HTMLElement
    diaryRow.click()
    await flush()

    expect(host.textContent).toContain('由日记页驱动')
    expect(host.querySelector('[data-testid="library-edit"]')).toBeNull()
    expect(host.querySelector('[data-testid="library-delete"]')).toBeNull()
    expect(host.querySelector('[data-testid="library-rebuild"]')).toBeNull()
    expect(host.textContent).toContain('内置库不可删除')
  })

  it('内置默认库也不显示删除入口', async () => {
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="default"]') as HTMLElement).click()
    await flush()

    expect(host.querySelector('[data-testid="library-delete"]')).toBeNull()
    expect(host.textContent).toContain('内置库不可删除')
  })

  it('默认库：可编辑、可改 AI 访问（PATCH 带 ai_access）', async () => {
    api.updateLibrary.mockResolvedValue({ ...DEFAULT_LIB, ai_access: false })
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="default"]') as HTMLElement).click()
    await flush()
    const toggle = host.querySelector('[data-testid="library-ai-access"]') as HTMLInputElement
    expect(toggle.checked).toBe(true)
    toggle.checked = false
    toggle.dispatchEvent(new Event('change'))
    await flush()

    expect(api.updateLibrary).toHaveBeenCalledWith('default', { ai_access: false })
    expect(host.querySelector('[data-testid="library-notice"]')?.textContent)
      .toContain('已关闭 AI')
  })

  it('新建知识库提交名称/说明/类型并选中新库', async () => {
    api.createLibrary.mockResolvedValue({ ...NOTES_LIB, library_id: 'lib_new', name: '新库' })
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="library-create-open"]') as HTMLButtonElement).click()
    await flush()
    const inputs = host.querySelectorAll('[data-testid="library-create-form"] input')
    ;(inputs[0] as HTMLInputElement).value = '新库'
    ;(inputs[0] as HTMLInputElement).dispatchEvent(new Event('input'))
    ;(inputs[1] as HTMLInputElement).value = '放论文'
    ;(inputs[1] as HTMLInputElement).dispatchEvent(new Event('input'))
    ;(host.querySelector('[data-testid="library-create-submit"]') as HTMLButtonElement).click()
    await flush()
    await flush()

    expect(api.createLibrary).toHaveBeenCalledWith({
      name: '新库', description: '放论文', type: 'text',
    })
    expect(host.querySelector('[data-testid="library-notice"]')?.textContent).toContain('已创建')
  })

  it('新建默认不勾「让 AI 可以读这个库」：不勾就不碰 AI 访问接口', async () => {
    api.createLibrary.mockResolvedValue({ ...NOTES_LIB, library_id: 'lib_new', name: '新库' })
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="library-create-open"]') as HTMLButtonElement).click()
    await flush()
    const access = host.querySelector('[data-testid="library-create-ai-access"]') as HTMLInputElement
    expect(access).not.toBeNull()
    expect(access.checked).toBe(false)
    expect(host.querySelector('[data-testid="library-create-form"]')?.textContent)
      .toContain('让 AI 可以读这个库')

    const inputs = host.querySelectorAll('[data-testid="library-create-form"] input')
    ;(inputs[0] as HTMLInputElement).value = '新库'
    ;(inputs[0] as HTMLInputElement).dispatchEvent(new Event('input'))
    ;(host.querySelector('[data-testid="library-create-submit"]') as HTMLButtonElement).click()
    await flush()
    await flush()

    expect(api.setLibraryAccess).not.toHaveBeenCalled()
    expect(host.querySelector('[data-testid="library-notice"]')?.textContent).toContain('已创建')
  })

  it('勾选「让 AI 可以读这个库」：建库成功后用 AI 访问接口置为可读', async () => {
    api.createLibrary.mockResolvedValue({ ...NOTES_LIB, library_id: 'lib_new', name: '新库' })
    api.setLibraryAccess.mockResolvedValue({
      state: 'ready', revision: 1,
      libraries: [{ library_id: 'lib_new', name: '新库', ai_access: true }],
    })
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="library-create-open"]') as HTMLButtonElement).click()
    await flush()
    const inputs = host.querySelectorAll('[data-testid="library-create-form"] input')
    ;(inputs[0] as HTMLInputElement).value = '新库'
    ;(inputs[0] as HTMLInputElement).dispatchEvent(new Event('input'))
    const access = host.querySelector('[data-testid="library-create-ai-access"]') as HTMLInputElement
    access.checked = true
    access.dispatchEvent(new Event('change'))
    ;(host.querySelector('[data-testid="library-create-submit"]') as HTMLButtonElement).click()
    await flush()
    await flush()

    expect(api.createLibrary).toHaveBeenCalledTimes(1)
    expect(api.setLibraryAccess).toHaveBeenCalledWith('lib_new', true)
    expect(host.querySelector('[data-testid="library-notice"]')?.textContent)
      .toContain('AI 可以读这个库')
  })

  it('勾选后授权失败：库照样建好，提示可重试且不阻塞建库', async () => {
    api.createLibrary.mockResolvedValue({ ...NOTES_LIB, library_id: 'lib_new', name: '新库' })
    api.setLibraryAccess.mockRejectedValue(new ApiError(
      'http', 503, '请求失败（HTTP 503）：library_access_unavailable',
      undefined, { error: 'library_access_unavailable' }))
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="library-create-open"]') as HTMLButtonElement).click()
    await flush()
    const inputs = host.querySelectorAll('[data-testid="library-create-form"] input')
    ;(inputs[0] as HTMLInputElement).value = '新库'
    ;(inputs[0] as HTMLInputElement).dispatchEvent(new Event('input'))
    const access = host.querySelector('[data-testid="library-create-ai-access"]') as HTMLInputElement
    access.checked = true
    access.dispatchEvent(new Event('change'))
    ;(host.querySelector('[data-testid="library-create-submit"]') as HTMLButtonElement).click()
    await flush()
    await flush()

    // 建库没有回滚：表单关闭、库列表照常刷新、提示写明可在这里重试。
    expect(host.querySelector('[data-testid="library-create-form"]')).toBeNull()
    const notice = host.querySelector('[data-testid="library-notice"]')?.textContent || ''
    expect(notice).toContain('已创建知识库「新库」')
    expect(notice).toContain('没能开启 AI 访问')
    expect(notice).toContain('AI 开关上重试')
    // 用告警色，避免看成完全成功
    expect(host.querySelector('[data-testid="library-notice"]')?.classList.contains('warn')).toBe(true)
    expect(host.querySelector('[data-testid="library-ai-access"]')).not.toBeNull()
  })

  it('逐库 AI 开关文案写明「AI 可以读 / AI 看不到」', async () => {
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="default"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="library-ai-access-label"]')?.textContent)
      .toContain('AI 可以读这个库')

    ;(host.querySelector('[data-library-id="lib_abc"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="library-ai-access-label"]')?.textContent)
      .toContain('AI 看不到这个库')
  })

  it('日记库显示当前可读并允许关闭；图库保持关闭', async () => {
    api.updateLibrary.mockResolvedValue({ ...DIARY_LIB, ai_access: false })
    seed([DEFAULT_LIB, DIARY_LIB, GALLERY_LIB])
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="diary"]') as HTMLElement).click()
    await flush()
    const diaryToggle = host.querySelector('[data-testid="library-ai-access"]') as HTMLInputElement
    expect(diaryToggle.checked).toBe(true)
    expect(host.querySelector('[data-testid="library-ai-access-label"]')?.textContent)
      .toContain('AI 可以读这个库')
    expect(host.querySelector('[data-testid="library-diary-access-hint"]')?.textContent)
      .toContain('关掉这个开关')
    diaryToggle.checked = false
    diaryToggle.dispatchEvent(new Event('change'))
    await flush()
    expect(api.updateLibrary).toHaveBeenCalledWith('diary', { ai_access: false })

    ;(host.querySelector('[data-library-id="gallery"]') as HTMLElement).click()
    await flush()
    const galleryToggle = host.querySelector('[data-testid="library-ai-access"]') as HTMLInputElement
    expect(galleryToggle.checked).toBe(false)
    expect(host.querySelector('[data-testid="library-ai-access-label"]')?.textContent)
      .toContain('AI 看不到这个库')
    expect(host.querySelector('[data-testid="library-gallery-access-hint"]')?.textContent)
      .toContain('图库默认关闭')
    expect(api.updateLibrary).toHaveBeenCalledTimes(1)
  })

  it('说明输入框提示 AI 会读这段，并给两个示例（新建与编辑）', async () => {
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="library-create-open"]') as HTMLButtonElement).click()
    await flush()
    const createHint = host.querySelector('[data-testid="library-create-form"]')?.textContent || ''
    expect(createHint).toContain('AI 会读这段判断该不该查这个库')
    expect(createHint).toContain('读书笔记与论文摘录')
    expect(createHint).toContain('工作周报与会议记录')

    ;(host.querySelector('[data-library-id="default"]') as HTMLElement).click()
    await flush()
    ;(host.querySelector('[data-testid="library-edit"]') as HTMLButtonElement).click()
    await flush()
    const editHint = host.querySelector('[data-testid="library-edit-form"]')?.textContent || ''
    expect(editHint).toContain('AI 会读这段判断该不该查这个库')
    expect(editHint).toContain('读书笔记与论文摘录')
  })

  it('删除库要二次确认，文案写明移入最近删除；成功后展示保留天数/资料数并通知刷新', async () => {
    api.deleteLibrary.mockResolvedValue({
      deleted: true, trash: true, mode: 'trash', restorable: true,
      item_type: 'library', library_id: 'lib_abc', name: '读书笔记',
      document_count: 7, retention_days: 30, expires_at: '2027-01-19T12:00:00Z',
    })
    const changed = vi.fn()
    const { host } = mount({ onChanged: changed })
    await flush()

    ;(host.querySelector('[data-library-id="lib_abc"]') as HTMLElement).click()
    await flush()
    ;(host.querySelector('[data-testid="library-delete"]') as HTMLButtonElement).click()
    await flush()

    expect(api.deleteLibrary).not.toHaveBeenCalled()
    expect(host.textContent).toContain('移入最近删除')
    expect(host.textContent).toContain('保留期内可恢复')
    expect(host.textContent).not.toContain('不可恢复，会删除原件')
    const confirm = host.querySelector('[data-testid="library-delete-confirm"]') as HTMLButtonElement
    expect(confirm.textContent).toContain('移入最近删除')
    confirm.click()
    await flush()

    expect(api.deleteLibrary).toHaveBeenCalledWith('lib_abc')
    const notice = host.querySelector('[data-testid="library-notice"]')?.textContent || ''
    expect(notice).toContain('移入最近删除')
    expect(notice).toContain('7 份资料')
    expect(notice).toContain('30 天')
    expect(notice).toContain('恢复')
    expect(notice).not.toContain('不可恢复')
    // 删库后记忆页要刷新资料列表、最近删除与存储占用。
    expect(changed).toHaveBeenCalled()
  })

  it.each([
    [400, 'confirm_required', '删库需要显式确认'],
    [409, 'index_job_running', '正在重建索引'],
    [409, 'library_directory_managed', '目录同步的知识库由源目录管理'],
    [503, 'catalog_unavailable', '知识库目录暂不可用'],
  ])('删库 %i %s 给出明确提示且保留库', async (status, code, message) => {
    api.deleteLibrary.mockRejectedValue(new ApiError(
      'http', status, `请求失败（HTTP ${status}）：${code}`, undefined, { error: code }))
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="lib_abc"]') as HTMLElement).click()
    await flush()
    ;(host.querySelector('[data-testid="library-delete"]') as HTMLButtonElement).click()
    await flush()
    ;(host.querySelector('[data-testid="library-delete-confirm"]') as HTMLButtonElement).click()
    await flush()

    expect(host.textContent).toContain(message)
    expect(host.querySelector('[data-library-id="lib_abc"]')).not.toBeNull()
  })

  it('删库 404 视为已被删除：刷新列表并移除该条目', async () => {
    api.deleteLibrary.mockRejectedValue(new ApiError(
      'http', 404, '请求失败（HTTP 404）：library_not_found',
      undefined, { error: 'library_not_found' }))
    const changed = vi.fn()
    const { host } = mount({ onChanged: changed })
    await flush()

    ;(host.querySelector('[data-library-id="lib_abc"]') as HTMLElement).click()
    await flush()
    ;(host.querySelector('[data-testid="library-delete"]') as HTMLButtonElement).click()
    await flush()

    // 服务端下一次列表不再返回该库（已被别处删除）。
    api.listLibraries.mockResolvedValue({
      default_library_id: 'default',
      libraries: [DEFAULT_LIB, DIARY_LIB],
      count: 2,
    })
    ;(host.querySelector('[data-testid="library-delete-confirm"]') as HTMLButtonElement).click()
    await flush()
    await flush()

    expect(host.textContent).toContain('已经不存在')
    expect(host.querySelector('[data-library-id="lib_abc"]')).toBeNull()
    expect(changed).toHaveBeenCalled()
  })

  it('不再提供恢复入口：历史 archived 库也没有「恢复知识库」', async () => {
    seed([DEFAULT_LIB, ARCHIVED_LIB])
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="lib_gone"]') as HTMLElement).click()
    await flush()

    expect(host.querySelector('[data-testid="library-restore"]')).toBeNull()
    expect(host.textContent).not.toContain('恢复知识库')
  })

  it('重建索引要二次确认，并把模式传给服务端（只影响该库）', async () => {
    api.rebuildLibraryIndex.mockResolvedValue({
      job_id: 'kjob_1',
      library_id: 'default',
      mode: 'full',
      state: 'queued',
      processed: 0,
      total: 8,
    })
    const changed = vi.fn()
    const { host } = mount({ onChanged: changed })
    await flush()

    ;(host.querySelector('[data-library-id="default"]') as HTMLElement).click()
    await flush()
    const mode = host.querySelector('.library-mode') as HTMLSelectElement
    mode.value = 'full'
    mode.dispatchEvent(new Event('change'))
    ;(host.querySelector('[data-testid="library-rebuild"]') as HTMLButtonElement).click()
    await flush()

    expect(api.rebuildLibraryIndex).not.toHaveBeenCalled()
    expect(host.textContent).toContain('只影响这个库')
    ;(host.querySelector('[data-testid="library-rebuild-confirm"]') as HTMLButtonElement).click()
    await flush()

    expect(api.rebuildLibraryIndex).toHaveBeenCalledWith('default', 'full')
    // 重建后通知记忆页：资料表回到第一页重新加载。
    expect(changed).toHaveBeenCalledTimes(1)
  })

  it('库内还有资料时提示改类型需要先移空', async () => {
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="default"]') as HTMLElement).click()
    await flush()
    ;(host.querySelector('[data-testid="library-edit"]') as HTMLButtonElement).click()
    await flush()

    expect(host.querySelector('[data-testid="library-edit-form"]')?.textContent)
      .toContain('改类型需要先把资料移空')
  })

  it('向量模型显示「跟随全局」（不做逐库选择）', async () => {
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="default"]') as HTMLElement).click()
    await flush()

    expect(host.textContent).toContain('跟随全局')
  })
})


// ---------------------------------------------------------------- 逐库 embedding 模型

describe('逐库 embedding 模型选择', () => {
  it('下拉列出「跟随全局」与可用向量空间，继承库默认选中跟随全局', async () => {
    const { host } = mount()
    await flush()

    const select = host.querySelector('[data-testid="library-embedding-select"]') as HTMLSelectElement
    expect(select).not.toBeNull()
    expect(select.value).toBe('')
    const labels = [...select.options].map((option) => option.textContent || '')
    expect(labels[0]).toContain('跟随全局')
    expect(labels.some((label) => label.includes('fake-16'))).toBe(true)
    expect(labels.some((label) => label.includes('broken-model'))).toBe(false)
    expect(host.querySelector('[data-testid="library-embedding-state"]')?.textContent)
      .toContain('跟随全局（继承默认空间）')
  })

  it('覆盖库选中绑定的空间并提示单独指定（覆盖默认空间）', async () => {
    const bound: KnowledgeLibrary = {
      ...DEFAULT_LIB,
      embedding: {
        inherited: false,
        display: 'fake-16 · 16 维',
        space_id: 'sp_2',
        override: 'sp_2',
        model: 'fake-16',
        dimensions: 16,
        status: 'active',
        requires_rebuild: true,
      },
    }
    seed([bound, DIARY_LIB])
    const { host } = mount()
    await flush()

    const select = host.querySelector('[data-testid="library-embedding-select"]') as HTMLSelectElement
    expect(select.value).toBe('sp_2')
    expect(host.querySelector('[data-testid="library-embedding-state"]')?.textContent)
      .toContain('单独指定模型（覆盖默认空间）')
    expect(host.querySelector('[data-testid="library-embedding-rebuild-hint"]')?.textContent)
      .toContain('重建索引')
  })

  it('选择新空间后 PATCH embedding_space_id 并显示需要重建提示', async () => {
    let current: KnowledgeLibrary[] = [DEFAULT_LIB, DIARY_LIB]
    const updated: KnowledgeLibrary = {
      ...DEFAULT_LIB,
      embedding: {
        inherited: false,
        display: 'fake-16 · 16 维',
        space_id: 'sp_2',
        override: 'sp_2',
        model: 'fake-16',
        dimensions: 16,
        status: 'active',
        requires_rebuild: true,
      },
    }
    api.listLibraries.mockImplementation(async () => ({
      default_library_id: 'default', libraries: current, count: current.length,
    }))
    api.updateLibrary.mockImplementation(async () => {
      current = [updated, DIARY_LIB]
      return updated
    })
    const { host } = mount()
    await flush()

    const select = host.querySelector('[data-testid="library-embedding-select"]') as HTMLSelectElement
    select.value = 'sp_2'
    select.dispatchEvent(new Event('change'))
    await flush()
    await flush()

    expect(api.updateLibrary).toHaveBeenCalledWith('default', {
      embedding_space_id: 'sp_2',
      expected_revision: 4,
    })
    const notice = host.querySelector('[data-testid="library-notice"]')?.textContent || ''
    expect(notice).toContain('已改用')
    expect(notice).toContain('重建索引')
    expect(host.querySelector('[data-testid="library-embedding-rebuild-hint"]')?.textContent)
      .toContain('重建索引')
    expect((host.querySelector('[data-testid="library-embedding-select"]') as HTMLSelectElement).value)
      .toBe('sp_2')
  })

  it('改回「跟随全局」PATCH embedding_space_id=null', async () => {
    const bound: KnowledgeLibrary = {
      ...NOTES_LIB,
      embedding: {
        inherited: false,
        display: 'fake-16 · 16 维',
        space_id: 'sp_2',
        override: 'sp_2',
        model: 'fake-16',
        dimensions: 16,
        status: 'active',
        requires_rebuild: false,
      },
    }
    seed([DEFAULT_LIB, bound])
    api.updateLibrary.mockResolvedValue({
      ...NOTES_LIB,
      embedding: { inherited: true, display: '跟随全局', space_id: 'sp_1' },
    })
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="lib_abc"]') as HTMLElement).click()
    await flush()
    const select = host.querySelector('[data-testid="library-embedding-select"]') as HTMLSelectElement
    expect(select.value).toBe('sp_2')
    select.value = ''
    select.dispatchEvent(new Event('change'))
    await flush()
    await flush()

    expect(api.updateLibrary).toHaveBeenCalledWith('lib_abc', {
      embedding_space_id: null,
      expected_revision: 2,
    })
    expect(host.querySelector('[data-testid="library-notice"]')?.textContent)
      .toContain('改回跟随全局')
  })

  it('保存失败保留原值并提示原因（不假装已切换）', async () => {
    api.updateLibrary.mockRejectedValue(new ApiError(
      'http', 409, '请求失败（HTTP 409）：embedding_space_incompatible',
      undefined, { error: 'embedding_space_incompatible' }))
    const { host } = mount()
    await flush()

    const select = host.querySelector('[data-testid="library-embedding-select"]') as HTMLSelectElement
    expect(select.value).toBe('')
    select.value = 'sp_2'
    select.dispatchEvent(new Event('change'))
    await flush()
    await flush()

    expect(api.updateLibrary).toHaveBeenCalledTimes(1)
    expect(select.value).toBe('')
    expect(host.querySelector('[data-testid="library-embedding-state"]')?.textContent)
      .toContain('跟随全局')
    expect(host.textContent).toContain('目标向量模型不可用或不兼容')
    expect(host.querySelector('[data-testid="library-notice"]')).toBeNull()
  })

  it('作业进行中改绑定被拒（409）时保留原值并提示稍后重试', async () => {
    api.updateLibrary.mockRejectedValue(new ApiError(
      'http', 409, '请求失败（HTTP 409）：library_embedding_binding_locked',
      undefined, { error: 'library_embedding_binding_locked' }))
    const { host } = mount()
    await flush()

    const select = host.querySelector('[data-testid="library-embedding-select"]') as HTMLSelectElement
    select.value = 'sp_2'
    select.dispatchEvent(new Event('change'))
    await flush()
    await flush()

    expect(select.value).toBe('')
    expect(host.textContent).toContain('正在重建索引，等完成后再更换向量模型')
  })

  it('日记库换模型提示由下次保存或夜间对账重建', async () => {
    const diaryBound: KnowledgeLibrary = {
      ...DIARY_LIB,
      embedding: {
        inherited: false,
        display: 'fake-16 · 16 维',
        space_id: 'sp_2',
        override: 'sp_2',
        model: 'fake-16',
        dimensions: 16,
        status: 'active',
        requires_rebuild: true,
      },
    }
    seed([DEFAULT_LIB, diaryBound])
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-library-id="diary"]') as HTMLElement).click()
    await flush()

    expect(host.querySelector('[data-testid="library-embedding-rebuild-hint"]')?.textContent)
      .toContain('夜间对账')
  })
})


describe('重建完成后的刷新', () => {
  it('重建作业完成后重新拉取库列表/详情并隐藏「需要重建」提示', async () => {
    vi.useFakeTimers()
    try {
      const needing: KnowledgeLibrary = {
        ...DEFAULT_LIB,
        embedding: {
          inherited: false,
          display: 'fake-16 · 16 维',
          space_id: 'sp_2',
          override: 'sp_2',
          model: 'fake-16',
          dimensions: 16,
          status: 'active',
          requires_rebuild: true,
        },
      }
      const done: KnowledgeLibrary = {
        ...needing,
        embedding: { ...needing.embedding!, requires_rebuild: false },
      }
      let current: KnowledgeLibrary[] = [needing, DIARY_LIB]
      let rebuildStarted = false
      let statusCalls = 0
      api.listEmbeddingSpaces.mockResolvedValue(EMBEDDING_SPACES)
      api.listLibraries.mockImplementation(async () => ({
        default_library_id: 'default',
        libraries: current,
        count: current.length,
      }))
      api.getLibraryIndex.mockImplementation(async (libraryId: string) => {
        const row = current.find((item) => item.library_id === libraryId)
        const base = row?.index ?? {
          state: 'empty', documents: 0, failed_documents: 0,
          chunks: 0, vectors: 0, missing_vectors: 0,
        }
        if (libraryId !== 'default' || !rebuildStarted) return base
        statusCalls += 1
        if (statusCalls === 1) {
          return {
            ...base,
            job: {
              job_id: 'kjob_1', library_id: 'default', mode: 'full',
              state: 'running', processed: 1, total: 8, error: null,
            },
          }
        }
        current = [done, DIARY_LIB]
        return {
          ...base,
          job: {
            job_id: 'kjob_1', library_id: 'default', mode: 'full',
            state: 'ready', processed: 8, total: 8, error: null,
          },
        }
      })
      api.rebuildLibraryIndex.mockImplementation(async () => {
        rebuildStarted = true
        return {
          job_id: 'kjob_1', library_id: 'default', mode: 'full',
          state: 'queued', processed: 0, total: 8,
        }
      })
      const changed = vi.fn()
      const { host } = mount({ onChanged: changed })
      await flush()
      await flush()

      expect(host.querySelector('[data-testid="library-embedding-rebuild-hint"]'))
        .not.toBeNull()

      ;(host.querySelector('[data-testid="library-rebuild"]') as HTMLButtonElement).click()
      await flush()
      ;(host.querySelector('[data-testid="library-rebuild-confirm"]') as HTMLButtonElement).click()
      await flush()
      await flush()

      // 作业仍在运行：轮询已排期，提示仍在
      expect(api.rebuildLibraryIndex).toHaveBeenCalledWith('default', 'missing')
      expect(host.querySelector('[data-testid="library-embedding-rebuild-hint"]'))
        .not.toBeNull()

      await vi.advanceTimersByTimeAsync(600)
      await flush()
      await flush()

      expect(host.querySelector('[data-testid="library-embedding-rebuild-hint"]'))
        .toBeNull()
      expect((host.querySelector('[data-testid="library-embedding-select"]') as HTMLSelectElement).value)
        .toBe('sp_2')
      expect(changed).toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('大库重建超过旧 60 秒上限仍持续轮询，卸载后停止轮询', async () => {
    vi.useFakeTimers()
    try {
      const needing: KnowledgeLibrary = {
        ...DEFAULT_LIB,
        embedding: {
          inherited: false,
          display: 'fake-16 · 16 维',
          space_id: 'sp_2',
          override: 'sp_2',
          model: 'fake-16',
          dimensions: 16,
          status: 'active',
          requires_rebuild: true,
        },
      }
      let statusCalls = 0
      api.listEmbeddingSpaces.mockResolvedValue(EMBEDDING_SPACES)
      api.listLibraries.mockResolvedValue({
        default_library_id: 'default',
        libraries: [needing, DIARY_LIB],
        count: 2,
      })
      api.getLibraryIndex.mockImplementation(async (libraryId: string) => {
        const base = needing.index ?? {
          state: 'empty', documents: 0, failed_documents: 0,
          chunks: 0, vectors: 0, missing_vectors: 0,
        }
        if (libraryId !== 'default') return base
        statusCalls += 1
        if (statusCalls > 110) {
          return {
            ...base,
            job: {
              job_id: 'kjob_long', library_id: 'default', mode: 'full',
              state: 'ready', processed: 8, total: 8, error: null,
            },
          }
        }
        return {
          ...base,
          job: {
            job_id: 'kjob_long', library_id: 'default', mode: 'full',
            state: 'running', processed: 1, total: 8, error: null,
          },
        }
      })
      api.rebuildLibraryIndex.mockResolvedValue({
        job_id: 'kjob_long', library_id: 'default', mode: 'full',
        state: 'queued', processed: 0, total: 8,
      })
      const { host, app } = mount()
      await flush()
      await flush()
      ;(host.querySelector('[data-testid="library-rebuild"]') as HTMLButtonElement).click()
      await flush()
      ;(host.querySelector('[data-testid="library-rebuild-confirm"]') as HTMLButtonElement).click()
      await flush()

      // 超过旧上限（100 次 * 600ms = 60s）后仍在轮询，直到第 111 次完成
      for (let index = 0; index < 110; index += 1) {
        await vi.advanceTimersByTimeAsync(600)
      }
      expect(statusCalls).toBeGreaterThan(100)
      await flush()
      expect(statusCalls).toBeGreaterThanOrEqual(111)
      expect(api.listLibraries.mock.calls.length).toBeGreaterThanOrEqual(2)

      app.unmount()
    } finally {
      vi.useRealTimers()
    }
  })

  it('重建轮询在组件卸载后停止（不留下定时器）', async () => {
    vi.useFakeTimers()
    try {
      let statusCalls = 0
      api.listEmbeddingSpaces.mockResolvedValue(EMBEDDING_SPACES)
      api.listLibraries.mockResolvedValue({
        default_library_id: 'default',
        libraries: [DEFAULT_LIB, DIARY_LIB],
        count: 2,
      })
      api.getLibraryIndex.mockImplementation(async () => {
        statusCalls += 1
        return {
          ...(DEFAULT_LIB.index ?? {
            state: 'empty', documents: 0, failed_documents: 0,
            chunks: 0, vectors: 0, missing_vectors: 0,
          }),
          job: {
            job_id: 'kjob_unmount', library_id: 'default', mode: 'full',
            state: 'running', processed: 1, total: 8, error: null,
          },
        }
      })
      api.rebuildLibraryIndex.mockResolvedValue({
        job_id: 'kjob_unmount', library_id: 'default', mode: 'full',
        state: 'queued', processed: 0, total: 8,
      })
      const { host, app } = mount()
      await flush()
      await flush()
      ;(host.querySelector('[data-testid="library-rebuild"]') as HTMLButtonElement).click()
      await flush()
      ;(host.querySelector('[data-testid="library-rebuild-confirm"]') as HTMLButtonElement).click()
      await flush()
      await vi.advanceTimersByTimeAsync(600)
      const callsBeforeUnmount = statusCalls
      expect(callsBeforeUnmount).toBeGreaterThanOrEqual(2)

      app.unmount()
      await vi.advanceTimersByTimeAsync(5000)
      expect(statusCalls).toBe(callsBeforeUnmount)
    } finally {
      vi.useRealTimers()
    }
  })

  it('轮询请求在途时卸载：返回后不再写状态也不再安排下一次轮询', async () => {
    vi.useFakeTimers()
    try {
      let statusCalls = 0
      let releaseInFlight: (value: unknown) => void = () => undefined
      api.listEmbeddingSpaces.mockResolvedValue(EMBEDDING_SPACES)
      api.listLibraries.mockResolvedValue({
        default_library_id: 'default',
        libraries: [DEFAULT_LIB, DIARY_LIB],
        count: 2,
      })
      api.getLibraryIndex.mockImplementation(async () => {
        statusCalls += 1
        if (statusCalls === 1) {
          return DEFAULT_LIB.index ?? {
            state: 'empty', documents: 0, failed_documents: 0,
            chunks: 0, vectors: 0, missing_vectors: 0,
          }
        }
        if (statusCalls === 2) {
          return new Promise((resolve) => {
            releaseInFlight = resolve
          })
        }
        return {
          ...(DEFAULT_LIB.index ?? {
            state: 'empty', documents: 0, failed_documents: 0,
            chunks: 0, vectors: 0, missing_vectors: 0,
          }),
          job: {
            job_id: 'kjob_inflight', library_id: 'default', mode: 'full',
            state: 'running', processed: 1, total: 8, error: null,
          },
        }
      })
      api.rebuildLibraryIndex.mockResolvedValue({
        job_id: 'kjob_inflight', library_id: 'default', mode: 'full',
        state: 'queued', processed: 0, total: 8,
      })
      const { host, app } = mount()
      await flush()
      await flush()
      ;(host.querySelector('[data-testid="library-rebuild"]') as HTMLButtonElement).click()
      await flush()
      ;(host.querySelector('[data-testid="library-rebuild-confirm"]') as HTMLButtonElement).click()
      await flush()
      // 第二次 getLibraryIndex 仍在途：此时卸载组件
      expect(statusCalls).toBe(2)
      app.unmount()
      releaseInFlight({
        ...(DEFAULT_LIB.index ?? {
          state: 'empty', documents: 0, failed_documents: 0,
          chunks: 0, vectors: 0, missing_vectors: 0,
        }),
        job: {
          job_id: 'kjob_inflight', library_id: 'default', mode: 'full',
          state: 'running', processed: 1, total: 8, error: null,
        },
      })
      await flush()
      await vi.advanceTimersByTimeAsync(5000)
      // 在途响应回来后不得再发请求或安排下一次轮询
      expect(statusCalls).toBe(2)
    } finally {
      vi.useRealTimers()
    }
  })
})