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

  it('deleteKnowledgeFile 走 DELETE /knowledge/files/{doc_id}，不带 confirm，返回移入最近删除字段', async () => {
    request.mockResolvedValue({
      deleted: true, trash: true, doc_id: 'kdoc_1', library_id: 'default',
      item_type: 'document', retention_days: 30,
      expires_at: '2027-01-19T12:00:00Z', status: 'ok',
    })

    const result = await knowledge.deleteKnowledgeFile('kdoc_1')

    expect(request).toHaveBeenLastCalledWith('DELETE', 'knowledge/files/kdoc_1')
    expect(result).toEqual({
      deleted: true, trash: true, doc_id: 'kdoc_1', library_id: 'default',
      item_type: 'document', retention_days: 30,
      expires_at: '2027-01-19T12:00:00Z', status: 'ok',
    })
  })

  it('deleteLibrary 在 query 带 confirm=<库 ID>，并按移入最近删除字段返回', async () => {
    request.mockResolvedValue({
      deleted: true, trash: true, mode: 'trash', restorable: true,
      item_type: 'library', library_id: 'lib_abc', name: '读书笔记',
      document_count: 3, retention_days: 30,
      expires_at: '2027-01-19T12:00:00Z',
    })

    const result = await knowledge.deleteLibrary('lib_abc')
    const { method, path, search } = lastCall()

    expect(method).toBe('DELETE')
    expect(path.split('?')[0]).toBe('knowledge/libraries/lib_abc')
    expect(search.get('confirm')).toBe('lib_abc')
    expect(result.mode).toBe('trash')
    expect(result.restorable).toBe(true)
    expect(result.retention_days).toBe(30)
    expect(result.document_count).toBe(3)
    expect(path).not.toContain('/restore')
  })

  it('restoreLibraryFromTrash 走 POST /knowledge/libraries/{id}/trash/restore', async () => {
    request.mockResolvedValue({ restored: true, library_id: 'lib_abc', name: '读书笔记' })

    const result = await knowledge.restoreLibraryFromTrash('lib_abc')

    expect(request).toHaveBeenLastCalledWith(
      'POST', 'knowledge/libraries/lib_abc/trash/restore')
    expect(result.restored).toBe(true)
  })

  it('listKnowledgeTrash 走 GET /knowledge/trash，可按库筛选并带分页参数', async () => {
    request.mockResolvedValue({
      items: [], next_cursor: 'cur_2', count: 0, retention_days: 30, purged_expired: 0,
    })

    await knowledge.listKnowledgeTrash({ library_id: 'notes', limit: 20, cursor: 'cur_1' })
    const { method, path, search } = lastCall()

    expect(method).toBe('GET')
    expect(path.startsWith('knowledge/trash?')).toBe(true)
    expect(search.get('library_id')).toBe('notes')
    expect(search.get('limit')).toBe('20')
    expect(search.get('cursor')).toBe('cur_1')
  })

  it('restoreKnowledgeTrashItem / purgeKnowledgeTrash 走统一最近删除端点', async () => {
    request.mockResolvedValueOnce({ restored: true, doc_id: 'kdoc_1', library_id: 'default' })
    await knowledge.restoreKnowledgeTrashItem('kdoc_1')
    expect(request).toHaveBeenLastCalledWith('POST', 'knowledge/trash/kdoc_1/restore')

    request.mockResolvedValueOnce({
      purged: 2, documents_removed: 2, libraries_removed: 1,
      assets_purged: 1, files_removed: 2, bytes_freed: 4096,
    })
    const result = await knowledge.purgeKnowledgeTrash({ library_id: 'notes' })
    const { method, path, search } = lastCall()
    expect(method).toBe('DELETE')
    expect(path.startsWith('knowledge/trash?')).toBe(true)
    expect(search.get('confirm')).toBe('1')
    expect(search.get('library_id')).toBe('notes')
    expect(result.bytes_freed).toBe(4096)
  })

  it('旧资料/恢复 helper 已删除（对应旧端点已移除）', () => {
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

describe('图库 API helper（未整理 / 搜索分页）', () => {
  it('listGalleryItems 的 unfiled 序列化为 unfiled=1，不传 album_id', async () => {
    request.mockResolvedValue({ items: [], next_cursor: null, count: 0 })

    await knowledge.listGalleryItems('gallery', { unfiled: true, tag: '海', limit: 30 })
    const { method, path, search } = lastCall()

    expect(method).toBe('GET')
    expect(path.startsWith('knowledge/libraries/gallery/items?')).toBe(true)
    expect(search.get('unfiled')).toBe('1')
    expect(search.get('album_id')).toBeNull()
    expect(search.get('tag')).toBe('海')
    expect(search.get('limit')).toBe('30')
  })

  it('searchGallery 把 q/limit/cursor/album/tag/unfiled 交给服务端并返回 total/next_cursor', async () => {
    request.mockResolvedValue({
      query: '海', items: [], count: 0, total: 7, next_cursor: 's_next',
    })

    const page = await knowledge.searchGallery('gallery', '海', {
      limit: 20, cursor: 's_cur', album_id: 'alb_1', tag: '风景', unfiled: false,
    })
    const { method, path, search } = lastCall()

    expect(method).toBe('GET')
    expect(path.startsWith('knowledge/libraries/gallery/search?')).toBe(true)
    expect(search.get('q')).toBe('海')
    expect(search.get('limit')).toBe('20')
    expect(search.get('cursor')).toBe('s_cur')
    expect(search.get('album_id')).toBe('alb_1')
    expect(search.get('tag')).toBe('风景')
    expect(search.get('unfiled')).toBeNull()
    expect(page.total).toBe(7)
    expect(page.next_cursor).toBe('s_next')
  })

  it('searchGallery 的 unfiled=true 序列化为 1，album_id 交由调用方省略', async () => {
    request.mockResolvedValue({ query: '海', items: [], count: 0, total: 0, next_cursor: null })

    await knowledge.searchGallery('gallery', '海', { unfiled: true })

    const { search } = lastCall()
    expect(search.get('unfiled')).toBe('1')
    expect(search.get('album_id')).toBeNull()  })
})

describe('setLibraryAccess 乐观锁参数', () => {
  it('传 expectedRevision 时放进请求体；不传时请求体只有 ai_access', async () => {
    request.mockResolvedValue({ state: 'ready', revision: 4, libraries: [] })

    await knowledge.setLibraryAccess('gallery', true, 3)
    expect(request).toHaveBeenLastCalledWith(
      'PUT', 'knowledge/access/gallery', { ai_access: true, expected_revision: 3 })

    await knowledge.setLibraryAccess('gallery', false)
    expect(request).toHaveBeenLastCalledWith(
      'PUT', 'knowledge/access/gallery', { ai_access: false })
  })
})
