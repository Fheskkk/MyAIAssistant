/**
 * AI 笔记只读接口层：两条 GET、路径只编码一次、notes_* 错误分类。
 *
 * 契约来源 `.agent/docs/notes/design/ai-workspace.md` §5：客户端的全部数据面就是
 * `GET /notes/tree` 与 `GET /notes/file?path=`；写接口为零。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  settings: { serverBase: 'http://127.0.0.1:8800', apiToken: 'token' },
}))

vi.mock('../src/stores/settings', () => ({ settings: mocks.settings }))

import {
  NotesApiError,
  fetchNote,
  fetchNotesTree,
  notesFailure,
  notesFailureDetail,
} from '../src/api/notes'

const fetchMock = vi.fn()
vi.stubGlobal('fetch', fetchMock)

function jsonResponse(body: unknown, status: number): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function lastCall(): { url: URL; init: RequestInit } {
  const call = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
  return {
    url: new URL(String(call?.[0])),
    init: (call?.[1] ?? {}) as RequestInit,
  }
}

async function failure(promise: Promise<unknown>): Promise<NotesApiError> {
  try {
    await promise
  } catch (error) {
    expect(error).toBeInstanceOf(NotesApiError)
    return error as NotesApiError
  }
  throw new Error('期望请求失败，但实际成功')
}

beforeEach(() => {
  fetchMock.mockReset()
})

describe('fetchNotesTree', () => {
  it('只调 GET /notes/tree，带 Bearer；返回树与全量统计', async () => {
    fetchMock.mockResolvedValue(jsonResponse({
      root: 'notes',
      generated_at: '2026-12-21T10:00:00+08:00',
      counts: { files: 2, dirs: 1, bytes: 4521 },
      truncated: false,
      children: [
        {
          type: 'dir',
          name: '周报',
          path: '周报',
          children: [
            {
              type: 'file',
              name: '2026-12.md',
              path: '周报/2026-12.md',
              size: 2103,
              mtime: '2026-12-21T09:12:00+08:00',
            },
          ],
        },
        { type: 'file', name: '总览.md', path: '总览.md', size: 2418 },
      ],
    }, 200))

    const tree = await fetchNotesTree()

    const { url, init } = lastCall()
    expect(url.pathname).toBe('/notes/tree')
    expect(init.method).toBe('GET')
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer token')
    expect(tree.counts).toEqual({ files: 2, dirs: 1, bytes: 4521 })
    expect(tree.children.map((entry) => entry.type)).toEqual(['dir', 'file'])
    const dir = tree.children[0]
    expect(dir?.type === 'dir' && dir.children[0]?.path).toBe('周报/2026-12.md')
  })

  it('空文档区是正常状态：children 空、统计全 0，不抛错', async () => {
    fetchMock.mockResolvedValue(jsonResponse({
      root: 'notes',
      generated_at: '2026-12-21T10:00:00+08:00',
      counts: { files: 0, dirs: 0, bytes: 0 },
      truncated: false,
      children: [],
    }, 200))

    const tree = await fetchNotesTree()
    expect(tree.children).toEqual([])
    expect(tree.counts.files).toBe(0)
    expect(tree.truncated).toBe(false)
  })

  it('丢弃不合规条目（缺 path / 未知 type），不因脏数据白屏', async () => {
    fetchMock.mockResolvedValue(jsonResponse({
      children: [
        { type: 'file', name: '没有路径' },
        { type: 'weird', path: 'x' },
        { type: 'file', name: 'a.md', path: '/a.md' },
      ],
    }, 200))

    const tree = await fetchNotesTree()
    expect(tree.children).toHaveLength(1)
    expect(tree.children[0]?.path).toBe('a.md')
    // 统计缺失时按 0 降级，不抛错
    expect(tree.counts).toEqual({ files: 0, dirs: 0, bytes: 0 })
  })
})

describe('fetchNote', () => {
  it('path 只编码一次：中文与空格往返一致，不出现二次编码', async () => {
    fetchMock.mockResolvedValue(jsonResponse({
      path: '周报/第 51 周 复盘.md',
      name: '第 51 周 复盘.md',
      size: 12,
      mtime: '2026-12-21T09:12:00+08:00',
      sha256: 'abc',
      encoding: 'utf-8',
      content: '# 复盘',
      truncated: false,
    }, 200))

    const note = await fetchNote('周报/第 51 周 复盘.md')

    const { url } = lastCall()
    expect(url.pathname).toBe('/notes/file')
    expect(url.searchParams.get('path')).toBe('周报/第 51 周 复盘.md')
    expect(url.search).toContain(
      '?path=%E5%91%A8%E6%8A%A5%2F%E7%AC%AC%2051%20%E5%91%A8%20%E5%A4%8D%E7%9B%98.md',
    )
    // 单次编码：原始编码串里不应出现表示「%」的 %25
    expect(url.search).not.toContain('%25')
    expect(note.content).toBe('# 复盘')
    expect(note.name).toBe('第 51 周 复盘.md')
  })

  it('缺正文视为协议不符：报错而不是假装空笔记', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ path: 'a.md', name: 'a.md' }, 200))
    const error = await failure(fetchNote('a.md'))
    expect(error.kind).toBe('unknown')
    expect(error.message).toContain('缺少正文')
  })

  it('空路径不发请求', async () => {
    const error = await failure(fetchNote('   '))
    expect(error.kind).toBe('invalid_path')
    expect(fetchMock).not.toHaveBeenCalled()
  })
})

describe('notes_* 错误码分类', () => {
  const CASES: { status: number; code: string; kind: string }[] = [
    { status: 503, code: 'notes_unavailable', kind: 'unavailable' },
    { status: 404, code: 'notes_not_found', kind: 'not_found' },
    { status: 400, code: 'notes_invalid_path', kind: 'invalid_path' },
    { status: 415, code: 'notes_unsupported_type', kind: 'unsupported_type' },
    { status: 413, code: 'notes_too_large', kind: 'too_large' },
  ]

  it('按服务端稳定码分类，并保留 detail', async () => {
    for (const item of CASES) {
      fetchMock.mockResolvedValue(jsonResponse({ error: item.code, detail: '后端说明' }, item.status))
      const error = await failure(fetchNotesTree())
      expect(error.kind).toBe(item.kind)
      expect(error.code).toBe(item.code)
      expect(notesFailure(error)).toBe(item.kind)
      expect(notesFailureDetail(error)).toBe('后端说明')
    }
  })

  it('401 归为 auth，令牌提示优先于路径类判断', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ error: 'unauthorized', detail: '令牌无效' }, 401))
    const error = await failure(fetchNotesTree())
    expect(error.kind).toBe('auth')
    expect(notesFailureDetail(error)).toBe('令牌无效')
  })

  it('网络不可达归为 network，保留服务地址提示', async () => {
    fetchMock.mockRejectedValue(new TypeError('failed to fetch'))
    const error = await failure(fetchNotesTree())
    expect(error.kind).toBe('network')
    expect(notesFailureDetail(error)).toContain('http://127.0.0.1:8800')
  })

  it('令牌/模型未配置的 503 不冒充笔记区故障', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ error: 'token_not_configured' }, 503))
    const error = await failure(fetchNotesTree())
    expect(error.kind).toBe('unknown')
  })
})
