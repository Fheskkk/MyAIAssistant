/**
 * 知识资料 API 契约（A2：唯一资料入口 + 硬删除）。
 *
 * - 列表只走 `GET /knowledge/files`，`library_id` / `q` / `status` / `limit` /
 *   `cursor` 原样交服务端（默认不带 `library_id`，由服务端排除日记与图库）；
 * - 删资料 `DELETE /knowledge/files/{doc_id}`，无 `confirm`，200 `{deleted,status}`；
 * - 410 `endpoint_gone`、403 `library_readonly`、404、503 `pg_failed` 分类；
 * - 客户端不再调用旧 `/files*`、`/knowledge/libraries/{id}/files*`、库恢复。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  settings: { serverBase: 'http://127.0.0.1:8800', apiToken: 'token' },
}))

vi.mock('../src/stores/settings', () => ({ settings: mocks.settings }))

import {
  KNOWLEDGE_FAILURE_TEXT,
  KnowledgeApiError,
  deleteKnowledgeFile,
  knowledgeFailure,
  knowledgeFailureText,
  listKnowledgeFiles,
} from '../src/api/knowledge'

const fetchMock = vi.fn()
vi.stubGlobal('fetch', fetchMock)

function jsonResponse(body: unknown, status: number): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function lastUrl(): URL {
  const call = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
  return new URL(String(call?.[0]))
}

function lastInit(): RequestInit {
  const call = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
  return (call?.[1] ?? {}) as RequestInit
}

async function failure(promise: Promise<unknown>): Promise<KnowledgeApiError> {
  try {
    await promise
  } catch (error) {
    expect(error).toBeInstanceOf(KnowledgeApiError)
    return error as KnowledgeApiError
  }
  throw new Error('期望请求失败，但实际成功')
}

beforeEach(() => {
  fetchMock.mockReset()
})

describe('listKnowledgeFiles（唯一入口 /knowledge/files）', () => {
  it('筛选参数全部交给服务端，不在客户端拼本地过滤', async () => {
    fetchMock.mockResolvedValue(jsonResponse({
      documents: [],
      count: 0,
      total: 0,
      total_bytes: 0,
      limit: 20,
      next_cursor: null,
    }, 200))

    await listKnowledgeFiles({
      library_id: 'proj',
      q: '手册',
      status: 'failed',
      limit: 20,
      cursor: 'c1',
    })

    const url = lastUrl()
    expect(url.pathname).toBe('/knowledge/files')
    expect(url.searchParams.get('library_id')).toBe('proj')
    expect(url.searchParams.get('q')).toBe('手册')
    expect(url.searchParams.get('status')).toBe('failed')
    expect(url.searchParams.get('limit')).toBe('20')
    expect(url.searchParams.get('cursor')).toBe('c1')
  })

  it('默认不带 library_id（服务端排除日记/图库），limit 缺省 50', async () => {
    fetchMock.mockResolvedValue(jsonResponse({
      documents: [{ doc_id: 'd1', filename: '手册.pdf', library_id: 'default' }],
      count: 1,
      total: 9,
      total_bytes: 2048,
      limit: 50,
      next_cursor: 'next',
    }, 200))

    const page = await listKnowledgeFiles()

    const url = lastUrl()
    expect(url.pathname).toBe('/knowledge/files')
    expect(url.searchParams.get('library_id')).toBeNull()
    expect(url.searchParams.get('status')).toBeNull()
    expect(url.searchParams.get('q')).toBeNull()
    expect(url.searchParams.get('limit')).toBe('50')
    expect(lastInit().method).toBe('GET')
    // total / total_bytes 是服务端全量口径，原样返回
    expect(page.total).toBe(9)
    expect(page.total_bytes).toBe(2048)
    expect(page.next_cursor).toBe('next')
    expect(page.count).toBe(1)
  })

  it('410 endpoint_gone：分类为已下线并提示升级，而不是普通失败', async () => {
    fetchMock.mockResolvedValue(jsonResponse(
      { error: 'endpoint_gone', detail: '旧资料入口已下线' },
      410,
    ))

    const error = await failure(listKnowledgeFiles())

    expect(error.kind).toBe('endpoint_gone')
    expect(error.status).toBe(410)
    expect(error.code).toBe('endpoint_gone')
    expect(error.message).toContain('升级')
    expect(error.message).not.toContain('endpoint_gone')
    expect(knowledgeFailure(error)).toBe('endpoint_gone')
    expect(knowledgeFailureText(error)).toBe(KNOWLEDGE_FAILURE_TEXT.endpoint_gone)
  })

  it('403 library_readonly：分类为只读库', async () => {
    fetchMock.mockResolvedValue(jsonResponse(
      { error: 'library_readonly', detail: '日记库只读' },
      403,
    ))

    const error = await failure(listKnowledgeFiles({ library_id: 'diary' }))

    expect(error.kind).toBe('library_readonly')
    expect(knowledgeFailureText(error)).toContain('只读')
  })
})

describe('deleteKnowledgeFile（硬删除，无 confirm）', () => {
  it('DELETE /knowledge/files/{doc_id}：doc_id 编码进路径，不带 confirm', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ deleted: true, status: 'ok' }, 200))

    const result = await deleteKnowledgeFile('kb/001')

    expect(result).toEqual({ deleted: true, status: 'ok' })
    const url = lastUrl()
    expect(url.pathname).toBe('/knowledge/files/kb%2F001')
    expect(url.search).toBe('')
    expect(lastInit().method).toBe('DELETE')
    expect(lastInit().body).toBeUndefined()
  })

  it('200 缺 status 时按 ok 兜底，deleted 缺失视为已删除', async () => {
    fetchMock.mockResolvedValue(jsonResponse({}, 200))

    await expect(deleteKnowledgeFile('d1')).resolves.toEqual({ deleted: true, status: 'ok' })
  })

  it('404：分类为已不存在（调用方按已删除处理）', async () => {
    fetchMock.mockResolvedValue(jsonResponse(
      { error: 'not_found', detail: '资料不存在' },
      404,
    ))

    const error = await failure(deleteKnowledgeFile('d1'))

    expect(error.kind).toBe('not_found')
    expect(error.status).toBe(404)
  })

  it('403 library_readonly：分类为只读，不可重试', async () => {
    fetchMock.mockResolvedValue(jsonResponse(
      { error: 'library_readonly', detail: '日记库只读' },
      403,
    ))

    const error = await failure(deleteKnowledgeFile('diary-1'))

    expect(error.kind).toBe('library_readonly')
  })

  it('503 pg_failed：分类为服务端暂时不可用（保留条目可重试）', async () => {
    fetchMock.mockResolvedValue(jsonResponse(
      { error: 'pg_failed', detail: '数据库暂时不可用' },
      503,
    ))

    const error = await failure(deleteKnowledgeFile('d1'))

    expect(error.kind).toBe('pg_failed')
    expect(knowledgeFailureText(error)).toContain('稍后重试')
  })

  it('缺 doc_id 时不发请求', async () => {
    const error = await failure(deleteKnowledgeFile('   '))

    expect(error.kind).toBe('unknown')
    expect(fetchMock).not.toHaveBeenCalled()
  })
})

describe('错误分类', () => {
  it('未知错误归 unknown，网络错误保留原始提示', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'))

    const error = await failure(deleteKnowledgeFile('d1'))

    expect(error.kind).toBe('unknown')
    expect(error.message).toContain('无法连接服务')
  })

  it('裸 status/code 对象也能分类（不依赖 instanceof ApiError）', () => {
    expect(knowledgeFailure({ status: 410, code: '' })).toBe('endpoint_gone')
    expect(knowledgeFailure({ status: 0, code: 'library_readonly' })).toBe('library_readonly')
    expect(knowledgeFailure({ status: 404, code: '' })).toBe('not_found')
    expect(knowledgeFailure({ status: 503, code: '' })).toBe('pg_failed')
    // 503 里的配置类错误不算数据库故障
    expect(knowledgeFailure({ status: 503, code: 'token_not_configured' })).toBe('unknown')
    expect(knowledgeFailure(new Error('boom'))).toBe('unknown')
  })
})
