/**
 * 「<助手名> 的笔记」动态标题：与桌面端共用同一组测试向量。
 * 规则：唯一来源 brand.ai_name；空/空白/未加载 → 整串「助手笔记」。
 */
import { describe, expect, it } from 'vitest'

import { notesTitle } from '../src/core/notesTitle'

describe('notesTitle', () => {
  it('用助手名拼出动态标题', () => {
    expect(notesTitle('zero')).toBe('zero 的笔记')
    expect(notesTitle('阿零')).toBe('阿零 的笔记')
    expect(notesTitle('  zero  ')).toBe('zero 的笔记')
  })

  it('名字为空、纯空白或缺失时整串替换为「助手笔记」', () => {
    expect(notesTitle('')).toBe('助手笔记')
    expect(notesTitle('   ')).toBe('助手笔记')
    expect(notesTitle(null)).toBe('助手笔记')
    expect(notesTitle(undefined)).toBe('助手笔记')
  })

  it('任何输入都不产生 undefined / 空标题', () => {
    for (const value of ['', ' ', null, undefined, '\n', '\t']) {
      const title = notesTitle(value as string | null | undefined)
      expect(title).toBe('助手笔记')
      expect(title).not.toContain('undefined')
    }
  })

  it('超长名字照原样保留（截断交给界面，不在纯函数里丢信息）', () => {
    const long = '很长的助手名'.repeat(30)
    expect(notesTitle(long)).toBe(`${long} 的笔记`)
  })
})
