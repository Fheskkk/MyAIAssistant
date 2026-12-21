import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as knowledgeApi from '../src/api/knowledge'
import type { UnifiedTrashItem } from '../src/api/knowledge'
import { ApiError } from '../src/api/client'
import KnowledgeTrashCard from '../src/views/settings/KnowledgeTrashCard.vue'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return { ...actual, apiRequest: vi.fn() }
})

vi.mock('../src/api/knowledge', async () => {
  const actual = await vi.importActual<typeof import('../src/api/knowledge')>('../src/api/knowledge')
  return {
    ...actual,
    listKnowledgeTrash: vi.fn(),
    restoreKnowledgeTrashItem: vi.fn(),
    restoreLibraryFromTrash: vi.fn(),
    purgeKnowledgeTrash: vi.fn(),
  }
})

const api = vi.mocked(knowledgeApi)

const LIBRARIES = [
  { library_id: 'default', name: '默认知识库' },
  { library_id: 'notes', name: '笔记' },
  { library_id: 'diary', name: '日记' },
]

const DOC_ITEM: UnifiedTrashItem = {
  trash_id: 'tr_doc',
  item_type: 'document',
  doc_id: 'kdoc_doc',
  library_id: 'default',
  library_name: '默认知识库',
  filename: '周报.md',
  size: 2048,
  asset_id: 'ast_doc',
  trash_path: '周报.md',
  deleted_at: '2026-12-20T12:00:00Z',
  expires_at: '2027-01-19T12:00:00Z',
  retention_days: 30,
  days_remaining: 29,
  document_count: 1,
}

const LIB_ITEM: UnifiedTrashItem = {
  trash_id: 'tr_lib',
  item_type: 'library',
  doc_id: null,
  library_id: 'lib_gone',
  library_name: '旧项目',
  filename: '旧项目',
  size: 8192,
  asset_id: null,
  trash_path: null,
  deleted_at: '2026-12-19T08:00:00Z',
  expires_at: '2027-01-18T08:00:00Z',
  retention_days: 30,
  days_remaining: 28,
  document_count: 4,
}

function page(items: UnifiedTrashItem[], next: string | null = null) {
  return {
    items,
    next_cursor: next,
    count: items.length,
    retention_days: 30,
    purged_expired: 0,
  }
}

function mount(handlers: Record<string, unknown> = {}): { host: HTMLElement; vm: any } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const vm = createApp(KnowledgeTrashCard, {
    libraries: LIBRARIES,
    ...handlers,
  }).mount(host)
  return { host, vm }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
}

function rows(host: HTMLElement): HTMLElement[] {
  return [...host.querySelectorAll('[data-testid="trash-item"]')] as HTMLElement[]
}

beforeEach(() => {
  vi.clearAllMocks()
  api.listKnowledgeTrash.mockResolvedValue(page([DOC_ITEM, LIB_ITEM]))
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('最近删除面板', () => {
  it('展示保留天数、条目类型、所属库、大小、到期时间与剩余天数；可按库筛选', async () => {
    const { host } = mount()
    await flush()

    expect(api.listKnowledgeTrash).toHaveBeenCalledWith({ library_id: null, limit: 50 })
    expect(host.querySelector('[data-testid="trash-retention"]')?.textContent)
      .toContain('保留 30 天')
    const items = rows(host)
    expect(items).toHaveLength(2)
    expect(items[0].dataset.itemType).toBe('document')
    expect(items[0].textContent).toContain('周报.md')
    expect(items[0].textContent).toContain('默认知识库')
    expect(items[0].textContent).toContain('资料文件')
    expect(items[0].textContent).toContain('2.0 KB')
    expect(items[0].textContent).toContain('还剩 29 天')
    expect(items[1].dataset.itemType).toBe('library')
    expect(items[1].textContent).toContain('旧项目')
    expect(items[1].textContent).toContain('知识库')
    expect(items[1].textContent).toContain('4 份资料')
    expect(items[1].querySelector('[data-testid="trash-restore"]')?.textContent)
      .toContain('恢复整库')

    // 已删除库不在父级库清单里，也要能按它筛选。
    const select = host.querySelector('[data-testid="trash-library-filter"]') as HTMLSelectElement
    const values = [...select.options].map((option) => option.value)
    expect(values).toContain('default')
    expect(values).toContain('notes')
    expect(values).toContain('lib_gone')
    expect(values).not.toContain('diary')

    api.listKnowledgeTrash.mockResolvedValue(page([LIB_ITEM]))
    select.value = 'lib_gone'
    select.dispatchEvent(new Event('change'))
    await flush()

    expect(api.listKnowledgeTrash).toHaveBeenLastCalledWith({ library_id: 'lib_gone', limit: 50 })
    expect(rows(host)).toHaveLength(1)
  })

  it('恢复资料/照片走统一恢复接口并移除条目；恢复整库走库恢复接口', async () => {
    api.restoreKnowledgeTrashItem.mockResolvedValue({
      restored: true, item_type: 'document', doc_id: 'kdoc_doc',
      library_id: 'default', title: '周报.md',
    })
    api.restoreLibraryFromTrash.mockResolvedValue({
      restored: true, item_type: 'library', library_id: 'lib_gone',
      name: '旧项目', ai_access: true, documents_restored: 4,
    })
    const changed = vi.fn()
    const { host } = mount({ onChanged: changed })
    await flush()

    ;(rows(host)[0].querySelector('[data-testid="trash-restore"]') as HTMLButtonElement).click()
    await flush()
    expect(api.restoreKnowledgeTrashItem).toHaveBeenCalledWith('kdoc_doc')
    expect(rows(host)).toHaveLength(1)
    expect(host.querySelector('[data-testid="trash-notice"]')?.textContent)
      .toContain('已恢复「周报.md」')

    ;(rows(host)[0].querySelector('[data-testid="trash-restore"]') as HTMLButtonElement).click()
    await flush()
    expect(api.restoreLibraryFromTrash).toHaveBeenCalledWith('lib_gone')
    expect(host.querySelector('[data-testid="trash-notice"]')?.textContent)
      .toContain('已恢复知识库「旧项目」')
    expect(host.querySelector('[data-testid="trash-notice"]')?.textContent).toContain('4 份资料')
    expect(rows(host)).toHaveLength(0)
    expect(host.querySelector('[data-testid="trash-empty"]')).not.toBeNull()
    expect(changed).toHaveBeenCalledTimes(2)
  })

  it('整库恢复 409 同名冲突：提示原因并保留条目在最近删除里', async () => {
    api.restoreLibraryFromTrash.mockRejectedValue(new ApiError(
      'http', 409, '已有同名知识库「旧项目」', undefined,
      { error: 'library_name_conflict' },
    ))
    const changed = vi.fn()
    const { host } = mount({ onChanged: changed })
    await flush()

    ;(rows(host)[1].querySelector('[data-testid="trash-restore"]') as HTMLButtonElement).click()
    await flush()

    expect(host.querySelector('.trash-card')?.textContent).toContain('已有同名知识库')
    expect(rows(host)).toHaveLength(2)
    expect(changed).not.toHaveBeenCalled()
  })

  it('清空需要二次确认：第一次只显示确认说明，第二次才调用清空接口并显示释放空间', async () => {
    api.purgeKnowledgeTrash.mockResolvedValue({
      purged: 2, documents_removed: 5, libraries_removed: 1,
      assets_purged: 2, files_removed: 5, bytes_freed: 10240,
    })
    api.listKnowledgeTrash.mockResolvedValueOnce(page([DOC_ITEM, LIB_ITEM]))
      .mockResolvedValue(page([]))
    const changed = vi.fn()
    const { host } = mount({ onChanged: changed })
    await flush()

    const purge = host.querySelector('[data-testid="trash-purge"]') as HTMLButtonElement
    purge.click()
    await flush()
    expect(api.purgeKnowledgeTrash).not.toHaveBeenCalled()
    expect(purge.textContent).toContain('确认清空')
    expect(host.querySelector('[data-testid="trash-purge-confirm-note"]')?.textContent)
      .toContain('永久删除')

    purge.click()
    await flush()
    expect(api.purgeKnowledgeTrash).toHaveBeenCalledWith({ library_id: null })
    const notice = host.querySelector('[data-testid="trash-notice"]')?.textContent || ''
    expect(notice).toContain('永久删除 5 份资料')
    expect(notice).toContain('1 个知识库')
    expect(notice).toContain('释放')
    expect(host.querySelector('[data-testid="trash-empty"]')).not.toBeNull()
    expect(changed).toHaveBeenCalled()
  })

  it('按库筛选后清空只清空该库；清空失败时提示原因并保留列表', async () => {
    api.listKnowledgeTrash.mockResolvedValue(page([DOC_ITEM]))
    api.purgeKnowledgeTrash.mockRejectedValue(new ApiError(
      'http', 400, '清空最近删除需要显式确认', undefined, { error: 'confirm_required' },
    ))
    const { host } = mount()
    await flush()

    const select = host.querySelector('[data-testid="trash-library-filter"]') as HTMLSelectElement
    select.value = 'default'
    select.dispatchEvent(new Event('change'))
    await flush()

    const purge = host.querySelector('[data-testid="trash-purge"]') as HTMLButtonElement
    purge.click()
    await flush()
    purge.click()
    await flush()

    expect(api.purgeKnowledgeTrash).toHaveBeenCalledWith({ library_id: 'default' })
    expect(host.querySelector('.trash-card')?.textContent).toContain('显式确认')
    expect(rows(host)).toHaveLength(1)
  })

  it('加载失败显示错误并可重试；恢复失败保留条目并给出原因', async () => {
    api.listKnowledgeTrash.mockRejectedValueOnce(new ApiError(
      'http', 503, '最近删除读取失败', undefined, { error: 'pg_failed' }))
    const { host } = mount()
    await flush()

    expect(host.querySelector('[data-testid="error-banner"]')?.textContent)
      .toContain('最近删除读取失败')
    expect(rows(host)).toHaveLength(0)

    api.listKnowledgeTrash.mockResolvedValue(page([DOC_ITEM]))
    ;(host.querySelector('[data-testid="trash-retry"]') as HTMLButtonElement).click()
    await flush()
    expect(rows(host)).toHaveLength(1)
    expect(host.querySelector('[data-testid="error-banner"]')).toBeNull()

    api.restoreKnowledgeTrashItem.mockRejectedValue(new ApiError(
      'http', 404, '最近删除里没有该资料', undefined,
      { error: 'document_not_found' }))
    ;(rows(host)[0].querySelector('[data-testid="trash-restore"]') as HTMLButtonElement).click()
    await flush()

    expect(host.querySelector('.trash-card')?.textContent).toContain('最近删除记录已不存在')
    expect(rows(host)).toHaveLength(1)
  })

  it('恢复进行中按钮禁用并显示恢复中…，完成后移除条目', async () => {
    let resolveRestore: ((value: unknown) => void) | null = null
    api.restoreKnowledgeTrashItem.mockReturnValue(new Promise((resolve) => {
      resolveRestore = resolve
    }) as ReturnType<typeof api.restoreKnowledgeTrashItem>)
    const { host } = mount()
    await flush()

    const button = rows(host)[0].querySelector(
      '[data-testid="trash-restore"]') as HTMLButtonElement
    button.click()
    await flush()

    expect(button.disabled).toBe(true)
    expect(button.textContent).toContain('恢复中')
    expect(rows(host)).toHaveLength(2)

    resolveRestore?.({ restored: true, doc_id: 'kdoc_doc', library_id: 'default' })
    await flush()

    expect(rows(host)).toHaveLength(1)
    expect(host.querySelector('[data-testid="trash-notice"]')?.textContent)
      .toContain('已恢复')
  })

  it('分页加载更多并去重', async () => {
    const second = { ...DOC_ITEM, trash_id: 'tr_doc_2', doc_id: 'kdoc_2', filename: '第二份.md' }
    api.listKnowledgeTrash
      .mockResolvedValueOnce(page([DOC_ITEM], 'cursor_1'))
      .mockResolvedValueOnce(page([DOC_ITEM, second], null))
    const { host } = mount()
    await flush()

    ;(host.querySelector('[data-testid="trash-show-more"]') as HTMLButtonElement).click()
    await flush()

    expect(api.listKnowledgeTrash).toHaveBeenLastCalledWith({
      library_id: null, limit: 50, cursor: 'cursor_1',
    })
    expect(rows(host)).toHaveLength(2)
    expect(host.querySelector('[data-testid="trash-show-more"]')).toBeNull()
  })
})