import { describe, expect, it } from 'vitest'

import { notesTitle } from '../src/lib/notesTitle'

describe('笔记页标题', () => {
  it('助手名非空时拼成「<助手名> 的笔记」', () => {
    expect(notesTitle('zero')).toBe('zero 的笔记')
    expect(notesTitle('小助手')).toBe('小助手 的笔记')
    expect(notesTitle('  日和  ')).toBe('日和 的笔记')
  })

  it('名字为空/全空白/未取到时整串替换为「助手笔记」', () => {
    expect(notesTitle('')).toBe('助手笔记')
    expect(notesTitle('   ')).toBe('助手笔记')
    expect(notesTitle(null)).toBe('助手笔记')
    expect(notesTitle(undefined)).toBe('助手笔记')
    expect(notesTitle('')).not.toContain('undefined')
  })

  it('超长名字原样保留，不截断标题字符串（截断交给界面样式）', () => {
    const longName = '很长的助手名'.repeat(8)
    const title = notesTitle(longName)
    expect(title).toBe(`${longName} 的笔记`)
    expect(title.endsWith(' 的笔记')).toBe(true)
  })
})
