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

function mountPage(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(MemoryView).mount(host)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

const ACCESS_VIEW = {
  state: 'ready', revision: 2,
  libraries: [
    { library_id: 'default', name: '默认知识库', ai_access: true },
    { library_id: 'notes', name: '笔记', ai_access: false },
  ],
}

beforeEach(() => {
  mockedRequest.mockReset()
  mockedRequest.mockImplementation(async (_method: string, path: string) => {
    if (path === 'knowledge/libraries') {
      return { libraries: [{ library_id: 'default', name: '默认知识库', ai_access: true }] }
    }
    if (path === 'knowledge/access') return ACCESS_VIEW
    if (path === 'recall/status') {
      return { conversation_index: { messages: 42, chunks: 50, vectors: 50, pending_messages: false } }
    }
    return { documents: [readyDoc] }
  })
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('记忆页', () => {
  it('渲染知识资料卡（状态/授权/资料三段）', async () => {
    const host = mountPage()
    await flush()

    expect(host.querySelector('[data-testid="knowledge-files-card"]')).not.toBeNull()
    expect(host.textContent).toContain('notes.md')
    expect(host.textContent).toContain('已就绪')
  })

  it('展示对话原文库说明与索引状态（来自 GET /recall/status 的 conversation_index）', async () => {
    const host = mountPage()
    await flush()

    expect(host.textContent).toContain('42')
    expect(host.textContent).not.toContain('状态不可用')
  })

  it('conversation_index 键缺席时显示「状态不可用」，不展示 0', async () => {
    mockedRequest.mockImplementation(async (_method: string, path: string) => {
      if (path === 'knowledge/libraries') {
        return { libraries: [{ library_id: 'default', name: '默认知识库', ai_access: true }] }
      }
      if (path === 'knowledge/access') return ACCESS_VIEW
      if (path === 'recall/status') return {}
      return { documents: [readyDoc] }
    })
    const host = mountPage()
    await flush()

    expect(host.textContent).toContain('状态不可用')
  })

  it('知识库授权卡：渲染开关并带 expected_revision 切换', async () => {
    const host = mountPage()
    await flush()

    const toggle = host.querySelector('[data-testid="knowledge-access-toggle-notes"]') as HTMLButtonElement
    expect(toggle).not.toBeNull()
    expect(toggle.getAttribute('aria-checked')).toBe('false')

    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'PUT' && path === 'knowledge/access/notes') {
        return { state: 'ready', revision: 3, libraries: [
          { library_id: 'default', name: '默认知识库', ai_access: true },
          { library_id: 'notes', name: '笔记', ai_access: true },
        ] }
      }
      if (path === 'knowledge/libraries') {
        return { libraries: [{ library_id: 'default', name: '默认知识库', ai_access: true }] }
      }
      if (path === 'knowledge/access') return ACCESS_VIEW
      if (path === 'recall/status') {
        return { conversation_index: { messages: 42, chunks: 50, vectors: 50, pending_messages: false } }
      }
      return { documents: [readyDoc] }
    })
    toggle.dispatchEvent(new Event('click'))
    await flush()

    const putCall = mockedRequest.mock.calls.find(
      (call) => call[0] === 'PUT' && call[1] === 'knowledge/access/notes',
    )
    expect(putCall?.[2]).toEqual({ ai_access: true, expected_revision: 2 })
  })

  it('知识库授权卡：409 冲突后重新拉取列表并提示重试', async () => {
    const host = mountPage()
    await flush()

    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'PUT' && path === 'knowledge/access/notes') {
        throw new ApiError(
          'http', 409, '请求失败（HTTP 409）：library_access_revision_conflict', { current_revision: 9 },
        )
      }
      if (path === 'knowledge/libraries') {
        return { libraries: [{ library_id: 'default', name: '默认知识库', ai_access: true }] }
      }
      if (path === 'knowledge/access') return ACCESS_VIEW
      if (path === 'recall/status') {
        return { conversation_index: { messages: 42, chunks: 50, vectors: 50, pending_messages: false } }
      }
      return { documents: [readyDoc] }
    })
    const toggle = host.querySelector('[data-testid="knowledge-access-toggle-notes"]') as HTMLButtonElement
    toggle.dispatchEvent(new Event('click'))
    await flush()

    expect(host.querySelector('[data-testid="knowledge-access-card"]')?.textContent).toContain('重试')
  })

  it.each([
    [400, 'invalid_content', '请求格式有误，请刷新后重试。'],
    [503, 'library_access_unavailable', '授权记录暂不可写，请稍后重试。'],
  ])('知识库授权卡：%i %s 显示简短中文提示，不露出原始错误码', async (status, code, message) => {
    const host = mountPage()
    await flush()

    mockedRequest.mockImplementation(async (method: string, path: string) => {
      if (method === 'PUT' && path === 'knowledge/access/notes') {
        throw new ApiError('http', status, `请求失败（HTTP ${status}）：${code}`)
      }
      if (path === 'knowledge/libraries') {
        return { libraries: [{ library_id: 'default', name: '默认知识库', ai_access: true }] }
      }
      if (path === 'knowledge/access') return ACCESS_VIEW
      if (path === 'recall/status') {
        return { conversation_index: { messages: 42, chunks: 50, vectors: 50, pending_messages: false } }
      }
      return { documents: [readyDoc] }
    })
    const toggle = host.querySelector('[data-testid="knowledge-access-toggle-notes"]') as HTMLButtonElement
    toggle.dispatchEvent(new Event('click'))
    await flush()

    const card = host.querySelector('[data-testid="knowledge-access-card"]')
    expect(card?.textContent).toContain(message)
    expect(card?.textContent).not.toContain(code)
    expect(card?.textContent).not.toContain('HTTP')
  })
})
