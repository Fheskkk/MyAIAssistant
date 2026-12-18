import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import KnowledgeFilesCard from '../src/views/settings/KnowledgeFilesCard.vue'

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

const mockedRequest = vi.mocked(apiRequest)

function mountCard(): { host: HTMLElement; vm: any } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const vm = createApp(KnowledgeFilesCard).mount(host)
  return { host, vm }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 6; index += 1) await Promise.resolve()
}

beforeEach(() => {
  mockedRequest.mockReset()
  vi.stubGlobal('fetch', vi.fn())
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
})

const readyDoc = {
  doc_id: 'kdoc_one',
  filename: 'notes.md',
  status: 'ready',
  chunk_count: 3,
  size: 128,
  ext: 'md',
  error: null,
  created_at: '2026-11-24T00:00:00Z',
}

const failedDoc = {
  doc_id: 'kdoc_two',
  filename: 'empty.txt',
  status: 'failed',
  chunk_count: 0,
  size: 0,
  ext: 'txt',
  error: '空文本（无可用正文）',
  created_at: '2026-11-24T00:01:00Z',
}

describe('KnowledgeFilesCard', () => {
  it('展示真实处理状态、chunk 数量与失败原因', async () => {
    mockedRequest.mockResolvedValue({ documents: [readyDoc, failedDoc] })

    const { host } = mountCard()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'knowledge/files')
    expect(host.textContent).toContain('notes.md')
    expect(host.textContent).toContain('已就绪')
    expect(host.textContent).toContain('3')
    expect(host.textContent).toContain('处理失败')
    expect(host.textContent).toContain('空文本（无可用正文）')
  })

  it('上传失败时显示后端返回的原因', async () => {
    mockedRequest.mockResolvedValue({ documents: [] })
    vi.mocked(fetch).mockResolvedValue({
      ok: false,
      status: 415,
      json: async () => ({ error: '不支持的文件格式' }),
    } as Response)

    const { host, vm } = mountCard()
    await flush()

    await vm.upload(new File(['docx'], 'legacy.docx'))
    await flush()

    expect(fetch).toHaveBeenCalledTimes(1)
    expect(host.textContent).toContain('不支持的文件格式')
  })

  it('上传携带所选知识库并在列表显示归属', async () => {
    mockedRequest.mockImplementation(async (_method: string, path: string) => {
      if (path === 'knowledge/libraries') {
        return {
          libraries: [
            { library_id: 'default', name: '默认知识库' },
            { library_id: 'notes', name: '笔记' },
          ],
        }
      }
      return { documents: [{ ...readyDoc, library_id: 'notes' }] }
    })
    vi.mocked(fetch).mockResolvedValue({
      ok: true,
      status: 201,
      json: async () => ({ status: 'ready' }),
    } as Response)

    const { host, vm } = mountCard()
    await flush()

    const select = host.querySelector(
      '[data-testid="knowledge-library-select"]',
    ) as HTMLSelectElement
    expect(select).toBeTruthy()
    select.value = 'notes'
    select.dispatchEvent(new Event('change'))
    await flush()

    await vm.upload(new File(['doc'], 'note.md'))
    await flush()

    const body = vi.mocked(fetch).mock.calls[0]?.[1]?.body as FormData
    expect(body.get('library_id')).toBe('notes')
    expect(host.textContent).toContain('笔记')
  })

  it('按库过滤资料列表时把 library_id 传给服务端', async () => {
    mockedRequest.mockImplementation(async (_method: string, path: string) => {
      if (path === 'knowledge/libraries') {
        return {
          libraries: [
            { library_id: 'default', name: '默认知识库' },
            { library_id: 'notes', name: '笔记' },
          ],
        }
      }
      if (path === 'knowledge/files?library_id=notes') {
        return { documents: [{ ...readyDoc, library_id: 'notes' }] }
      }
      return { documents: [] }
    })

    const { host } = mountCard()
    await flush()

    const filter = host.querySelector(
      '[data-testid="knowledge-list-library-filter"]',
    ) as HTMLSelectElement
    expect(filter).toBeTruthy()
    filter.value = 'notes'
    filter.dispatchEvent(new Event('change'))
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'knowledge/files?library_id=notes')
    expect(host.textContent).toContain('notes.md')
  })

  it('删除必须二次确认后才调用 DELETE', async () => {
    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'DELETE') return { deleted: 'kdoc_one', status: 'ok' }
      if (method === 'GET' && path === 'knowledge/files') {
        const stillThere = !mockedRequest.mock.calls.some(
          (call) => call[0] === 'DELETE',
        )
        return { documents: stillThere ? [readyDoc] : [] }
      }
      return {}
    })

    const { host } = mountCard()
    await flush()

    const requestButton = host.querySelector(
      '[data-testid="knowledge-delete-request"]',
    ) as HTMLButtonElement
    requestButton.click()
    await flush()

    expect(host.textContent).toContain('确认删除')
    expect(
      mockedRequest.mock.calls.some((call) => call[0] === 'DELETE'),
    ).toBe(false)

    const confirmButton = host.querySelector(
      '[data-testid="knowledge-delete-confirm"]',
    ) as HTMLButtonElement
    confirmButton.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('DELETE', 'knowledge/files/kdoc_one')
    expect(host.textContent).not.toContain('notes.md')
  })
})
