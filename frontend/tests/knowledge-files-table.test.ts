import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import KnowledgeFilesTable from '../src/views/settings/KnowledgeFilesTable.vue'

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

const mockedRequest = vi.mocked(apiRequest)

const LIBRARIES = [
  { library_id: 'default', name: '默认知识库' },
  { library_id: 'notes', name: '笔记' },
]

function doc(overrides: Record<string, unknown>): Record<string, unknown> {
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

function mountTable(props: {
  libraries?: { library_id: string; name: string }[]
  librariesReady?: boolean
} = {}): { host: HTMLElement; vm: any } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const vm = createApp(KnowledgeFilesTable, {
    libraries: props.libraries ?? LIBRARIES,
    librariesReady: props.librariesReady ?? true,
  }).mount(host)
  return { host, vm }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
}

function rows(host: HTMLElement): Element[] {
  return Array.from(host.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr'))
}

beforeEach(() => {
  mockedRequest.mockReset()
  mockedRequest.mockImplementation(async (_method: string, path: string) => {
    if (path === 'knowledge/files') return { documents: [doc({})] }
    return {}
  })
  vi.stubGlobal('fetch', vi.fn())
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
})

describe('KnowledgeFilesTable', () => {
  it('表格显示文件名/所属库/类型/大小/更新时间/索引状态', async () => {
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
  })

  it('服务端返回 updated_at 时显示真实时间，且不再提示字段缺失', async () => {
    mockedRequest.mockImplementation(async () => ({
      documents: [doc({
        updated_at: '2026-12-02T09:30:00+08:00',
        created_at: '2026-11-24T00:00:00+08:00',
      })],
    }))
    const { host } = mountTable()
    await flush()

    const row = rows(host)[0]
    expect(row.textContent).toContain('2026-12-02')
    expect(row.textContent).not.toContain('—')
    expect(host.querySelector('[data-testid="files-updated-note"]')).toBeNull()
  })

  it('部分资料缺 updated_at 时只提示缺失的条数', async () => {
    mockedRequest.mockImplementation(async () => ({
      documents: [
        doc({ doc_id: 'k1', filename: 'a.md', updated_at: '2026-12-02T09:30:00+08:00' }),
        doc({ doc_id: 'k2', filename: 'b.md' }),
      ],
    }))
    const { host } = mountTable()
    await flush()

    expect(host.querySelector('[data-testid="files-updated-note"]')?.textContent)
      .toContain('有 1 件资料没有更新时间')
  })

  it('日记与图库条目永远不进普通资料表（服务端漏过滤时前端双保险）', async () => {
    mockedRequest.mockImplementation(async () => ({
      documents: [
        doc({ doc_id: 'k1', filename: 'note.md' }),
        doc({ doc_id: 'k2', filename: '2026-12-01.md', library_id: 'diary' }),
        doc({ doc_id: 'k3', filename: 'photo.jpg', library_id: 'gallery' }),
      ],
    }))
    const { host } = mountTable()
    await flush()

    const text = host.querySelector('[data-testid="knowledge-files-table"]')?.textContent || ''
    expect(text).toContain('note.md')
    expect(text).not.toContain('2026-12-01.md')
    expect(text).not.toContain('photo.jpg')
    expect(rows(host)).toHaveLength(1)
  })

  it('按库筛选只保留该库资料；筛到空库显示「无筛选结果」与「看全部库」', async () => {
    mockedRequest.mockImplementation(async () => ({
      documents: [
        doc({ doc_id: 'k1', filename: 'note.md', library_id: 'default' }),
        doc({ doc_id: 'k2', filename: 'ideas.md', library_id: 'notes' }),
      ],
    }))
    const { host } = mountTable({
      libraries: [
        ...LIBRARIES,
        { library_id: 'empty', name: '空库' },
      ],
    })
    await flush()

    const select = host.querySelector('[data-testid="knowledge-list-library-filter"]') as HTMLSelectElement
    expect(select).not.toBeNull()
    select.value = 'notes'
    select.dispatchEvent(new Event('change'))
    await flush()

    expect(rows(host)).toHaveLength(1)
    expect(rows(host)[0].textContent).toContain('ideas.md')

    select.value = 'empty'
    select.dispatchEvent(new Event('change'))
    await flush()

    const empty = host.querySelector('[data-testid="knowledge-files-filter-empty"]')
    expect(empty?.textContent).toContain('这个库里还没有资料')
    expect(rows(host)).toHaveLength(0)

    const clear = empty?.querySelector('button') as HTMLButtonElement
    clear.click()
    await flush()
    expect(rows(host)).toHaveLength(2)
  })

  it('库清单不可用时不显示筛选下拉，并说明原因', async () => {
    const { host } = mountTable({ libraries: [], librariesReady: false })
    await flush()

    expect(host.querySelector('[data-testid="knowledge-list-library-filter"]')).toBeNull()
    expect(host.textContent).toContain('库清单不可用，暂不能按库筛选')
    expect(host.textContent).toContain('notes.md')
  })

  it('空列表显示空态；列表读取失败显示失败态并可重试', async () => {
    mockedRequest.mockImplementation(async () => ({ documents: [] }))
    const first = mountTable()
    await flush()
    expect(first.host.querySelector('[data-testid="knowledge-files-empty"]')).not.toBeNull()

    document.body.innerHTML = ''
    mockedRequest.mockImplementation(async () => {
      throw new Error('后端不可达')
    })
    const { host } = mountTable()
    await flush()
    expect(host.querySelector('[data-testid="knowledge-files-failure"]')?.textContent)
      .toContain('后端不可达')

    mockedRequest.mockImplementation(async () => ({ documents: [doc({})] }))
    const retry = host.querySelector('[data-testid="knowledge-files-retry"]') as HTMLButtonElement
    expect(retry).not.toBeNull()
    retry.click()
    await flush()
    expect(rows(host)).toHaveLength(1)
  })

  it('存在失败资料时给出部分失败提示，并在状态列标出处理失败', async () => {
    mockedRequest.mockImplementation(async () => ({
      documents: [
        doc({ doc_id: 'k1', filename: 'ok.md' }),
        doc({
          doc_id: 'k2', filename: 'bad.txt', status: 'failed', ext: 'txt',
          error: '空文本（无可用正文）',
        }),
      ],
    }))
    const { host } = mountTable()
    await flush()

    expect(host.querySelector('[data-testid="knowledge-files-partial"]')?.textContent)
      .toContain('1 件资料处理失败')
    expect(host.textContent).toContain('空文本（无可用正文）')
  })

  it('长列表只显示前 50 条并写明总数，可继续展开', async () => {
    const many = Array.from({ length: 60 }, (_, index) => doc({
      doc_id: `kdoc_${index}`,
      filename: `note-${String(index).padStart(2, '0')}.md`,
    }))
    mockedRequest.mockImplementation(async () => ({ documents: many }))
    const { host } = mountTable()
    await flush()

    expect(rows(host)).toHaveLength(50)
    expect(host.querySelector('[data-testid="knowledge-files-truncated"]')?.textContent)
      .toContain('显示前 50 条，共 60 条')

    const more = host.querySelector('[data-testid="knowledge-files-show-more"]') as HTMLButtonElement
    more.click()
    await flush()
    expect(rows(host)).toHaveLength(60)
    expect(host.querySelector('[data-testid="knowledge-files-truncated"]')).toBeNull()
  })

  it('上传带归属库，成功后重读列表（POST /knowledge/files）', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 201,
      json: async () => ({ status: 'ready', doc_id: 'kdoc_new' }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    const { host, vm } = mountTable()
    await flush()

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
    const listCalls = mockedRequest.mock.calls.filter((item) => item[1] === 'knowledge/files')
    expect(listCalls.length).toBeGreaterThanOrEqual(2)
  })

  it('删除需二次确认，确认后调用 DELETE 并重读列表', async () => {
    const { host } = mountTable()
    await flush()

    const request = host.querySelector('[data-testid="knowledge-delete-request"]') as HTMLButtonElement
    request.click()
    await flush()
    const confirm = host.querySelector('[data-testid="knowledge-delete-confirm"]') as HTMLButtonElement
    expect(confirm).not.toBeNull()
    confirm.click()
    await flush()

    const deleteCall = mockedRequest.mock.calls.find((item) => item[0] === 'DELETE')
    expect(deleteCall?.[1]).toBe('knowledge/files/kdoc_one')
  })
})
