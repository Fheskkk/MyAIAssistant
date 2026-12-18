import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DiarySaveResult } from '../src/api/diary'

vi.mock('../src/api/diary', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/diary')>()
  return { ...actual, importDiaryFile: vi.fn() }
})

import { DiaryImportError, importDiaryFile } from '../src/api/diary'
import {
  __resetDiaryImportForTests,
  diaryImport,
  retryFailedDiaryImport,
  startDiaryImport,
  type DiaryImportRetryPolicy,
} from '../src/stores/diaryImport'

const mockedImport = vi.mocked(importDiaryFile)

/** 测试用零等待重试策略。 */
const zeroWait: DiaryImportRetryPolicy = {
  maxRetries: 3,
  wait: async () => {},
}

function file(name: string): File {
  return new File(['正文'], name)
}

function imported(date: string): DiarySaveResult {
  return {
    date, exists: true, markdown: '正文', version: 'v1',
    updated_at: null, ai_status: 'unread',
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  __resetDiaryImportForTests()
})

describe('日记导入重试', () => {
  it('5xx（服务重启窗口）自动重试后成功', async () => {
    mockedImport
      .mockRejectedValueOnce(new DiaryImportError('导入失败（HTTP 502）', 502))
      .mockRejectedValueOnce(new DiaryImportError('导入失败（HTTP 503）', 503))
      .mockResolvedValueOnce(imported('2026-12-01'))

    await startDiaryImport([file('2026-12-01.md')], zeroWait)

    expect(mockedImport).toHaveBeenCalledTimes(3)
    expect(diaryImport.succeeded).toBe(1)
    expect(diaryImport.failed).toBe(0)
    expect(diaryImport.retryPending).toBe(0)
  })

  it('网络错误自动重试后成功', async () => {
    mockedImport
      .mockRejectedValueOnce(new DiaryImportError('导入失败（网络错误）', 0))
      .mockResolvedValueOnce(imported('2026-12-02'))

    await startDiaryImport([file('2026-12-02.md')], zeroWait)

    expect(mockedImport).toHaveBeenCalledTimes(2)
    expect(diaryImport.succeeded).toBe(1)
    expect(diaryImport.failed).toBe(0)
  })

  it('服务端 4xx（日期/文件不合法）不重试', async () => {
    mockedImport.mockRejectedValue(new DiaryImportError('无法确定导入日期', 400))

    await startDiaryImport([file('2026-12-01.md')], zeroWait)

    expect(mockedImport).toHaveBeenCalledTimes(1)
    expect(diaryImport.failed).toBe(1)
    expect(diaryImport.retryPending).toBe(0)
  })

  it.each(['notes.md', '2026-09.md', '2026-02-30.md', '2026-12-03.csv'])(
    '文件名 %s 在客户端直接失败，不上传且不重试',
    async (name) => {
      await startDiaryImport([file(name)], zeroWait)

      expect(mockedImport).not.toHaveBeenCalled()
      expect(diaryImport.failed).toBe(1)
      expect(diaryImport.succeeded).toBe(0)
      expect(diaryImport.retryPending).toBe(0)
      expect(diaryImport.failures[0]).toContain('YYYY-MM-DD')
    },
  )

  it('重试耗尽后保留可重试失败项，并支持手动重试成功', async () => {
    mockedImport.mockRejectedValue(new DiaryImportError('导入失败（HTTP 502）', 502))

    await startDiaryImport([file('2026-12-01.md'), file('2026-12-02.md')], zeroWait)

    expect(mockedImport).toHaveBeenCalledTimes(2 * (1 + zeroWait.maxRetries))
    expect(diaryImport.failed).toBe(2)
    expect(diaryImport.retryPending).toBe(2)

    mockedImport.mockReset()
    mockedImport
      .mockResolvedValueOnce(imported('2026-12-01'))
      .mockResolvedValueOnce(imported('2026-12-02'))

    await retryFailedDiaryImport(zeroWait)

    expect(mockedImport).toHaveBeenCalledTimes(2)
    expect(diaryImport.succeeded).toBe(2)
    expect(diaryImport.failed).toBe(0)
    expect(diaryImport.retryPending).toBe(0)
  })

  it('手动重试后仍失败的文件继续保留，可再次重试', async () => {
    mockedImport.mockRejectedValue(new DiaryImportError('导入失败（HTTP 502）', 502))
    await startDiaryImport([file('2026-12-01.md')], zeroWait)

    mockedImport.mockReset()
    mockedImport.mockRejectedValue(new DiaryImportError('导入失败（HTTP 502）', 502))
    await retryFailedDiaryImport(zeroWait)

    expect(diaryImport.failed).toBe(1)
    expect(diaryImport.retryPending).toBe(1)
  })
})
