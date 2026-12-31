import { describe, expect, it } from 'vitest'

import {
  IMAGE_ONLY_TEXT,
  MAX_IMAGE_TEXT,
  UNSUPPORTED_MEDIA_TEXT,
  daysUntil,
  describeErrorCode,
  formatBatchOutcome,
  formatBytes,
  itemLabel,
  tagNames,
  validateImportFile,
} from '../src/gallery/format'

describe('图库导入前置校验', () => {
  it('音视频一律拦下，文案与服务端 415 一致', () => {
    expect(validateImportFile({ name: 'a.mp4', type: 'video/mp4', size: 10 }))
      .toBe(UNSUPPORTED_MEDIA_TEXT)
    expect(validateImportFile({ name: 'a.amr', type: '', size: 10 }))
      .toBe(UNSUPPORTED_MEDIA_TEXT)
  })

  it('非图片拒绝，错误给的是“只支持图片”而不是静默失败', () => {
    expect(validateImportFile({ name: 'a.pdf', type: 'application/pdf', size: 10 }))
      .toBe(IMAGE_ONLY_TEXT)
  })

  it('超过 20MB 拒绝，20MB 整通过', () => {
    expect(validateImportFile({ name: 'a.png', type: 'image/png', size: 20 * 1024 * 1024 + 1 }))
      .toBe(MAX_IMAGE_TEXT)
    expect(validateImportFile({ name: 'a.png', type: 'image/png', size: 20 * 1024 * 1024 })).toBe('')
  })

  it('常见图片通过（MIME 缺失时看扩展名）', () => {
    expect(validateImportFile({ name: 'a.png', type: 'image/png', size: 1024 })).toBe('')
    expect(validateImportFile({ name: 'a.JPEG', type: '', size: 1024 })).toBe('')
  })
})

describe('标签与标题归一化', () => {
  it('服务端对象标签与纯字符串都能读出名字', () => {
    expect(tagNames({ tags: [{ tag_id: 't1', name: '海' }, '旅行', { name: '  ' }] }))
      .toEqual(['海', '旅行'])
    expect(tagNames([])).toEqual([])
  })

  it('标题回退顺序：标题 → 文件名 → 备注 → doc_id', () => {
    expect(itemLabel({ doc_id: 'd', asset_id: 'a', title: '海边', filename: 'x.png' })).toBe('海边')
    expect(itemLabel({ doc_id: 'd', asset_id: 'a', filename: 'x.png' })).toBe('x.png')
    expect(itemLabel({ doc_id: 'd', asset_id: 'a', note: '很短' })).toBe('很短')
    expect(itemLabel({ doc_id: 'd', asset_id: 'a' })).toBe('d')
  })
})

describe('批量结果口径', () => {
  const name = (id: string): string => `图-${id}`

  it('全部成功不会提到失败', () => {
    const outcome = formatBatchOutcome(
      { action: 'delete', requested: 3, succeeded: 3, failed: [] }, name)
    expect(outcome.kind).toBe('ok')
    expect(outcome.text).toBe('已处理 3 张')
    expect(outcome.failures).toEqual([])
  })

  it('部分失败必须同时给出成功与失败数量，并逐条列出', () => {
    const outcome = formatBatchOutcome({
      action: 'add_tags',
      requested: 2,
      succeeded: 1,
      failed: [{ doc_id: 'a', error: 'item_not_found' }],
    }, name)
    expect(outcome.kind).toBe('partial')
    expect(outcome.text).toContain('成功 1 张')
    expect(outcome.text).toContain('失败 1 张')
    expect(outcome.failures[0]).toBe('图-a：照片已不在（可能被其他设备删除或已过期清理）')
  })

  it('全部失败不得显示为成功', () => {
    const outcome = formatBatchOutcome({
      action: 'delete',
      requested: 2,
      succeeded: 0,
      failed: [
        { doc_id: 'a', error: 'item_not_found' },
        { doc_id: 'b', error: 'pg_failed' },
      ],
    }, name)
    expect(outcome.kind).toBe('failed')
    expect(outcome.text).toContain('没有一张处理成功')
    expect(outcome.failures).toHaveLength(2)
  })
})

describe('展示辅助', () => {
  it('字节格式化', () => {
    expect(formatBytes(0)).toBe('0 B')
    expect(formatBytes(2048)).toBe('2.0 KB')
    expect(formatBytes(5 * 1024 * 1024)).toBe('5.0 MB')
  })

  it('最近删除剩余天数', () => {
    const future = new Date(Date.now() + 2 * 86400000).toISOString()
    expect(daysUntil(future)).toBe(2)
    expect(daysUntil(new Date(Date.now() - 1000).toISOString())).toBe(0)
    expect(daysUntil(null)).toBeNull()
  })

  it('未知错误码原样展示，常见码翻中文', () => {
    expect(describeErrorCode('item_not_found')).toContain('照片已不在')
    expect(describeErrorCode('weird_code')).toBe('weird_code')
    expect(describeErrorCode('')).toContain('服务端未给出原因')
  })
})
