import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return { ...actual, apiRequest: vi.fn() }
})

import { ApiError, apiRequest } from '../src/api/client'
import { fetchNote, fetchNotesTree, notesErrorDetail } from '../src/api/notes'

const mockedRequest = vi.mocked(apiRequest)

beforeEach(() => {
  mockedRequest.mockReset()
  mockedRequest.mockResolvedValue({} as never)
})

describe('笔记只读接口封装', () => {
  it('树接口只有 GET notes/tree', async () => {
    await fetchNotesTree()
    expect(mockedRequest).toHaveBeenCalledTimes(1)
    expect(mockedRequest).toHaveBeenCalledWith('GET', 'notes/tree')
  })

  it('单篇路径只编码一次（中文、空格、斜杠）', async () => {
    await fetchNote('周报/第 51 周复盘.md')
    expect(mockedRequest).toHaveBeenCalledWith(
      'GET',
      'notes/file?path=%E5%91%A8%E6%8A%A5%2F%E7%AC%AC%2051%20%E5%91%A8%E5%A4%8D%E7%9B%98.md',
    )
  })

  it('已经带 % 的路径不会被二次编码成别的文件', async () => {
    await fetchNote('a%b.md')
    expect(mockedRequest).toHaveBeenCalledWith('GET', 'notes/file?path=a%25b.md')
  })

  it('notes_* 错误码映射成可操作的中文说明', () => {
    const cases: Array<[string, string]> = [
      ['notes_unavailable', '笔记区暂时不可用'],
      ['notes_not_found', '已经不存在'],
      ['notes_invalid_path', '路径不合法'],
      ['notes_unsupported_type', '只支持 Markdown'],
      ['notes_too_large', '超过大小上限'],
    ]
    for (const [code, expected] of cases) {
      const error = new ApiError('http', 503, '请求失败', undefined, { error: code })
      expect(notesErrorDetail(error)).toContain(expected)
    }
  })

  it('未登记的码用后端中文说明，网络错误用原始信息', () => {
    const unknown = new ApiError('http', 400, '请求失败（HTTP 400）：mystery', '后端说原因', { error: 'mystery' })
    expect(notesErrorDetail(unknown)).toBe('后端说原因')
    const network = new ApiError('network', 0, '无法连接服务')
    expect(notesErrorDetail(network)).toBe('无法连接服务')
    expect(notesErrorDetail(new Error('boom'))).toBe('boom')
  })
})
