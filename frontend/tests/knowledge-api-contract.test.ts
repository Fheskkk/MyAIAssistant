import { beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import * as knowledge from '../src/api/knowledge'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return { ...actual, apiRequest: vi.fn() }
})

const request = vi.mocked(apiRequest)

/** 取最近一次请求的路径并按 query 解析，避免依赖参数拼接顺序。 */
function lastCall(): { method: string; path: string; search: URLSearchParams } {
  const [method, path] = request.mock.calls.at(-1) as [string, string]
  return { method, path, search: new URLSearchParams(path.split('?')[1] || '') }
}

beforeEach(() => {
  request.mockReset()
})

describe('知识资料 API helper（唯一入口契约）', () => {
  it('listKnowledgeFiles 默认不带 library_id（服务端隐藏日记/图库）', async () => {
    request.mockResolvedValue({
      documents: [], count: 0, total: 0, total_bytes: 0, limit: 50, next_cursor: null,
    })

    await knowledge.listKnowledgeFiles()

    expect(request).toHaveBeenLastCalledWith('GET', 'knowledge/files')
  })

  it('listKnowledgeFiles 的 library_id/q/status/limit/cursor 全部交给服务端', async () => {
    request.mockResolvedValue({
      documents: [], count: 0, total: 3, total_bytes: 99, limit: 20, next_cursor: 'next_1',
    })

    const page = await knowledge.listKnowledgeFiles({
      library_id: 'notes', q: '报表', status: 'failed', limit: 20, cursor: 'cur_1',
    })
    const { method, path, search } = lastCall()

    expect(method).toBe('GET')
    expect(path.startsWith('knowledge/files?')).toBe(true)
    expect(search.get('library_id')).toBe('notes')
    expect(search.get('q')).toBe('报表')
    expect(search.get('status')).toBe('failed')
    expect(search.get('limit')).toBe('20')
    expect(search.get('cursor')).toBe('cur_1')
    expect(page.total_bytes).toBe(99)
  })

  it('deleteKnowledgeFile 走 DELETE /knowledge/files/{doc_id}，不带 confirm', async () => {
    request.mockResolvedValue({ deleted: true, status: 'ok' })

    const result = await knowledge.deleteKnowledgeFile('kdoc_1')

    expect(request).toHaveBeenLastCalledWith('DELETE', 'knowledge/files/kdoc_1')
    expect(result).toEqual({ deleted: true, status: 'ok' })
  })

  it('deleteLibrary 在 query 带 confirm=<库 ID>，并按硬删字段返回', async () => {
    request.mockResolvedValue({
      deleted: true,
      mode: 'hard',
      library_id: 'lib_abc',
      documents_removed: 3,
      assets_removed: 2,
      restorable: false,
    })

    const result = await knowledge.deleteLibrary('lib_abc')
    const { method, path, search } = lastCall()

    expect(method).toBe('DELETE')
    expect(path.split('?')[0]).toBe('knowledge/libraries/lib_abc')
    expect(search.get('confirm')).toBe('lib_abc')
    expect(result.mode).toBe('hard')
    expect(result.documents_removed).toBe(3)
    expect(result.assets_removed).toBe(2)
    expect(result.restorable).toBe(false)
  })

  it('旧资料/恢复 helper 已删除（对应端点已 410 endpoint_gone）', () => {
    for (const name of [
      'listLibraryFiles',
      'uploadLibraryFile',
      'deleteLibraryFile',
      'restoreLibrary',
    ]) {
      expect(name in knowledge).toBe(false)
    }
  })
})


describe('逐库 embedding API helper', () => {
  it('listEmbeddingSpaces 读取 GET knowledge/embeddings/spaces', async () => {
    request.mockResolvedValue({ default_space_id: 'sp_1', spaces: [] })

    await knowledge.listEmbeddingSpaces()

    expect(request).toHaveBeenLastCalledWith('GET', 'knowledge/embeddings/spaces')
  })

  it('updateLibrary 支持 embedding_space_id（null = 回继承）与乐观锁', async () => {
    request.mockResolvedValue({ library_id: 'default' })

    await knowledge.updateLibrary('default', {
      embedding_space_id: null,
      expected_revision: 3,
    })

    expect(request).toHaveBeenLastCalledWith(
      'PATCH', 'knowledge/libraries/default',
      { embedding_space_id: null, expected_revision: 3 },
    )
  })
})
