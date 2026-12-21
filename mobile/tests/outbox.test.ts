import { describe, expect, it } from 'vitest'

import { deliveredClientIds, parseOutbox, retryDelayMs } from '../src/core/outbox'

describe('parseOutbox', () => {
  it('空/损坏 JSON 返回空数组', () => {
    expect(parseOutbox(null)).toEqual([])
    expect(parseOutbox('')).toEqual([])
    expect(parseOutbox('not-json')).toEqual([])
    expect(parseOutbox('{"a":1}')).toEqual([])
  })

  it('校验必填字段并按幂等键去重（旧版 sessionId 字段被忽略）', () => {
    const entries = parseOutbox(
      JSON.stringify([
        { clientMessageId: 'c1', sessionId: 's1', text: '你好', state: 'pending', attempts: 2 },
        { clientMessageId: 'c1', sessionId: 's1', text: '重复', state: 'pending' },
        { clientMessageId: '', sessionId: 's1', text: '缺键' },
        { clientMessageId: 'c2', sessionId: 's1', text: '旧版带会话编号仍保留' },
        { clientMessageId: 'c3', sessionId: 's1', text: '' },
        'junk',
      ]),
    )

    expect(entries).toHaveLength(2)
    expect(entries[0]).toMatchObject({ clientMessageId: 'c1', attempts: 2, state: 'pending' })
    expect(entries[0]).not.toHaveProperty('sessionId')
    expect(entries[1]).toMatchObject({ clientMessageId: 'c2', text: '旧版带会话编号仍保留' })
  })

  it('重启恢复：sent/sending 回到 pending，failed 保留', () => {
    const entries = parseOutbox(
      JSON.stringify([
        { clientMessageId: 'a', sessionId: 's', text: 'x', state: 'sent' },
        { clientMessageId: 'b', sessionId: 's', text: 'y', state: 'sending' },
        { clientMessageId: 'c', sessionId: 's', text: 'z', state: 'failed' },
      ]),
    )

    expect(entries.map((entry) => entry.state)).toEqual(['pending', 'pending', 'failed'])
  })
})

describe('retryDelayMs', () => {
  it('按阶梯递增并封顶', () => {
    expect(retryDelayMs(1)).toBe(2000)
    expect(retryDelayMs(2)).toBe(5000)
    expect(retryDelayMs(3)).toBe(15000)
    expect(retryDelayMs(4)).toBe(60000)
    expect(retryDelayMs(5)).toBe(300000)
    expect(retryDelayMs(99)).toBe(300000)
    expect(retryDelayMs(0)).toBe(2000)
  })
})

describe('deliveredClientIds', () => {
  it('收集历史快照中的幂等键', () => {
    const set = deliveredClientIds([
      { clientMessageId: 'a' },
      { clientMessageId: undefined },
      { clientMessageId: 'b' },
    ])
    expect([...set]).toEqual(['a', 'b'])
  })
})
