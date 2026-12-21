import { describe, expect, it } from 'vitest'

import { normalizeMessageList } from '../src/api/normalize'
import { mergeServerHistory } from '../src/chat/historyMerge'
import type { MergeEntryShape, MergeOptions, ServerHistoryMessage } from '../src/chat/historyMerge'

type TestEntry = MergeEntryShape

function entry(partial: Partial<TestEntry> & { role: TestEntry['role'] }): TestEntry {
  return {
    content: '',
    timestamp: '2026-01-01T10:00:00+08:00',
    ...partial,
  }
}

function serverMessage(
  partial: Partial<ServerHistoryMessage> & { role: string; content: string },
): ServerHistoryMessage {
  return { ts: '2026-01-01T10:00:00+08:00', ...partial }
}

function toEntry(message: ServerHistoryMessage): TestEntry {
  return entry({
    role: message.role === 'assistant' ? 'assistant' : 'user',
    content: message.content ?? '',
    timestamp: message.ts ?? '',
    eventId: message.event_id,
    clientMessageId: message.client_message_id,
    incomplete: message.incomplete,
  })
}

describe('mergeServerHistory', () => {
  it('按 event_id 去重，无新增时 changed=false', () => {
    const transcript = [entry({ role: 'user', content: '你好', eventId: 'evt_1' })]
    const merged = mergeServerHistory(
      transcript,
      [serverMessage({ role: 'user', content: '你好', event_id: 'evt_1' })],
      toEntry,
    )

    expect(merged.changed).toBe(false)
    expect(merged.entries).toHaveLength(1)
    expect(merged.settledStreaming).toBe(false)
  })

  it('本地乐观条按 client_message_id 就地升级，不产生重复气泡', () => {
    const local = entry({ role: 'user', content: '发送中', clientMessageId: 'cmid-1' })
    const merged = mergeServerHistory(
      [local],
      [
        serverMessage({
          role: 'user',
          content: '发送中',
          event_id: 'evt_9',
          client_message_id: 'cmid-1',
        }),
      ],
      toEntry,
    )

    expect(merged.changed).toBe(true)
    expect(merged.entries).toHaveLength(1)
    expect(merged.entries[0].eventId).toBe('evt_9')
    expect(merged.entries[0].clientMessageId).toBe('cmid-1')
  })

  it('他端用户消息插入到流式气泡之前（保持问答时序）', () => {
    const streaming = entry({
      role: 'assistant',
      content: '回复中',
      streaming: true,
      timestamp: '2026-01-01T10:05:00+08:00',
    })
    const merged = mergeServerHistory(
      [streaming],
      [
        serverMessage({
          role: 'user',
          content: '他端的提问',
          event_id: 'evt_u',
          ts: '2026-01-01T10:04:00+08:00',
        }),
      ],
      toEntry,
    )

    expect(merged.entries.map((item) => item.role)).toEqual(['user', 'assistant'])
    expect(merged.entries[0].content).toBe('他端的提问')
    expect(merged.entries[1].streaming).toBe(true)
    expect(merged.settledStreaming).toBe(false)
  })

  it('断线期间该轮已收尾：权威 assistant 消息替换本地残片并标记 settledStreaming', () => {
    const streaming = entry({
      role: 'assistant',
      content: '前几个字',
      streaming: true,
      timestamp: '2026-01-01T10:05:00+08:00',
    })
    const merged = mergeServerHistory(
      [streaming],
      [
        serverMessage({
          role: 'assistant',
          content: '完整回复',
          event_id: 'evt_a',
          ts: '2026-01-01T10:05:30+08:00',
        }),
      ],
      toEntry,
    )

    expect(merged.settledStreaming).toBe(true)
    expect(merged.entries).toHaveLength(1)
    expect(merged.entries[0].content).toBe('完整回复')
    expect(merged.entries[0].eventId).toBe('evt_a')
    expect(merged.entries[0].streaming).toBe(false)
  })

  it('更早的缺失 assistant 消息走插入分支，不替换当前流式残片', () => {
    const streaming = entry({
      role: 'assistant',
      content: '本轮回复中',
      streaming: true,
      timestamp: '2026-01-01T10:10:00+08:00',
    })
    const merged = mergeServerHistory(
      [streaming],
      [
        serverMessage({
          role: 'assistant',
          content: '上一轮的回复',
          event_id: 'evt_old',
          ts: '2026-01-01T09:00:00+08:00',
        }),
      ],
      toEntry,
    )

    expect(merged.settledStreaming).toBe(false)
    expect(merged.entries.map((item) => item.content)).toEqual(['上一轮的回复', '本轮回复中'])
    expect(merged.entries[1].streaming).toBe(true)
  })

  it('无流式气泡时按服务端顺序追加', () => {
    const transcript = [entry({ role: 'user', content: '旧消息', eventId: 'evt_1' })]
    const merged = mergeServerHistory(
      transcript,
      [
        serverMessage({ role: 'user', content: '新问题', event_id: 'evt_2', ts: '2026-01-01T11:00:00+08:00' }),
        serverMessage({ role: 'assistant', content: '新回答', event_id: 'evt_3', ts: '2026-01-01T11:00:05+08:00' }),
      ],
      toEntry,
    )

    expect(merged.entries.map((item) => item.content)).toEqual(['旧消息', '新问题', '新回答'])
    expect(merged.entries.map((item) => item.eventId)).toEqual(['evt_1', 'evt_2', 'evt_3'])
  })

  it('停止/中断后待对账的占位气泡（不再流式）被权威 assistant 消息原地替换，且不算 settledStreaming', () => {
    const awaiting = entry({
      role: 'assistant',
      content: '说到一半',
      awaitingReconcile: 0,
      timestamp: '2026-01-01T10:05:00+08:00',
    })
    const merged = mergeServerHistory(
      [awaiting],
      [
        serverMessage({
          role: 'assistant',
          content: '说到一半',
          event_id: 'evt_b',
          ts: '2026-01-01T10:05:10+08:00',
          incomplete: true,
        }),
      ],
      toEntry,
    )

    expect(merged.entries).toHaveLength(1)
    expect(merged.entries[0].eventId).toBe('evt_b')
    expect(merged.entries[0].incomplete).toBe(true)
    expect(merged.entries[0].awaitingReconcile).toBeUndefined()
    // 这一轮早已结束：不得借此改写当前运行态（settledStreaming 只属于活的流式气泡）
    expect(merged.settledStreaming).toBe(false)
  })

  it('待对账的占位气泡不是他端消息的插入锚点：更晚的消息追加在它之后', () => {
    const awaiting = entry({
      role: 'assistant',
      content: '说到一半',
      awaitingReconcile: 0,
      timestamp: '2026-01-01T10:05:00+08:00',
    })
    const merged = mergeServerHistory(
      [awaiting],
      [
        serverMessage({
          role: 'user',
          content: '他端后来的提问',
          event_id: 'evt_u',
          ts: '2026-01-01T10:06:00+08:00',
        }),
      ],
      toEntry,
    )

    expect(merged.entries.map((item) => item.content)).toEqual(['说到一半', '他端后来的提问'])
    expect(merged.entries[0].awaitingReconcile).toBe(0)
  })

  it('有多个候选占位气泡时，权威消息认领时间戳不晚于它的最近一个', () => {
    const older = entry({
      role: 'assistant',
      content: '上一轮被停止',
      awaitingReconcile: 0,
      timestamp: '2026-01-01T10:00:00+08:00',
    })
    const live = entry({
      role: 'assistant',
      content: '本轮回复中',
      streaming: true,
      timestamp: '2026-01-01T10:10:00+08:00',
    })

    // 上一轮的未完成回复（10:01）只够得着较早的那个，流式气泡不受影响
    const first = mergeServerHistory(
      [older, live],
      [serverMessage({
        role: 'assistant', content: '上一轮被停止', event_id: 'evt_a',
        ts: '2026-01-01T10:01:00+08:00', incomplete: true,
      })],
      toEntry,
    )
    expect(first.entries.map((item) => item.eventId)).toEqual(['evt_a', undefined])
    expect(first.entries[1].streaming).toBe(true)
    expect(first.settledStreaming).toBe(false)

    // 本轮的回复（10:12）两个都够得着，认领最近的（流式的）那个
    const second = mergeServerHistory(
      [older, live],
      [serverMessage({
        role: 'assistant', content: '本轮完整回复', event_id: 'evt_b', ts: '2026-01-01T10:12:00+08:00',
      })],
      toEntry,
    )
    expect(second.entries.map((item) => item.eventId)).toEqual([undefined, 'evt_b'])
    expect(second.entries[0].content).toBe('上一轮被停止')
    expect(second.settledStreaming).toBe(true)
  })

  it('快照序号大于标记序号且仍无人认领：清除待对账标记；序号不大于或未给出则保持待对账', () => {
    const awaiting = entry({
      role: 'assistant',
      content: '说到一半',
      awaitingReconcile: 3,
      timestamp: '2026-01-01T10:05:00+08:00',
    })

    const noSeq = mergeServerHistory([awaiting], [], toEntry)
    expect(noSeq.changed).toBe(false)
    const sameSeq = mergeServerHistory([awaiting], [], toEntry, { snapshotSeq: 3 })
    expect(sameSeq.changed).toBe(false)
    expect(sameSeq.entries[0].awaitingReconcile).toBe(3)

    const later = mergeServerHistory([awaiting], [], toEntry, { snapshotSeq: 4 })
    expect(later.changed).toBe(true)
    expect(later.entries[0].awaitingReconcile).toBeUndefined()
    expect(later.entries[0].content).toBe('说到一半')
    expect(awaiting.awaitingReconcile).toBe(3) // 不修改传入的条目
  })

  it('claimOnly：只认领占位气泡，不追加、不插入快照里的其他消息，也不配对乐观条目', () => {
    const awaiting = entry({
      role: 'assistant',
      content: '说到一半',
      awaitingReconcile: 0,
      timestamp: '2026-01-01T10:05:00+08:00',
    })
    const optimistic = entry({ role: 'user', content: '发送中', clientMessageId: 'cmid-1' })
    // 快照按服务端落账顺序（升序）：无关的 assistant 消息在本轮用户消息之前
    const snapshot = [
      serverMessage({ role: 'user', content: '很久以前的提问', event_id: 'evt_old', ts: '2020-01-01T00:00:00+08:00' }),
      serverMessage({ role: 'assistant', content: '无关的主动消息', event_id: 'evt_o', ts: '2026-01-01T09:00:00+08:00' }),
      serverMessage({
        role: 'user', content: '发送中', event_id: 'evt_u', client_message_id: 'cmid-1',
        ts: '2026-01-01T10:04:00+08:00',
      }),
      serverMessage({
        role: 'assistant', content: '说到一半', event_id: 'evt_b', ts: '2026-01-01T10:05:10+08:00',
        incomplete: true,
      }),
    ]

    const merged = mergeServerHistory([optimistic, awaiting], snapshot, toEntry, { claimOnly: true })

    expect(merged.entries.map((item) => item.eventId)).toEqual([undefined, 'evt_b'])
    expect(merged.entries[1].incomplete).toBe(true)
    expect(merged.entries[0].clientMessageId).toBe('cmid-1')

    // 没有任何占位气泡可认领：整份快照都不产生变化
    const untouched = mergeServerHistory([optimistic], snapshot, toEntry, { claimOnly: true })
    expect(untouched.changed).toBe(false)
    expect(untouched.entries).toEqual([optimistic])
  })

  // ── 位置配对：待对账的占位气泡认领「配对用户消息之后的第一条 assistant 回复」，
  //    与客户端/服务端时钟差无关；配对未知才回退到时间戳规则 ──

  /** 本地一轮：用户乐观条（带发送幂等键）+ 停止后待对账的占位气泡（客户端时钟 10:05:03）。 */
  function stoppedTurn(): TestEntry[] {
    return [
      entry({
        role: 'user', content: '继续讲讲', clientMessageId: 'cmid-1', timestamp: '2026-01-01T10:05:00+08:00',
      }),
      entry({
        role: 'assistant', content: '说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:05:03+08:00',
      }),
    ]
  }

  /** 服务端落账的同一轮：用户消息带同一个幂等键；回复的时间戳由调用方指定。 */
  function persistedTurn(replyTs: string): ServerHistoryMessage[] {
    return [
      serverMessage({
        role: 'user', content: '继续讲讲', event_id: 'evt_u', client_message_id: 'cmid-1',
        ts: '2026-01-01T10:04:50+08:00',
      }),
      serverMessage({
        role: 'assistant', content: '说到一半', event_id: 'evt_b', ts: replyTs, incomplete: true,
      }),
    ]
  }

  const MODES: Array<[string, MergeOptions]> = [['整段合并', {}], ['只认领', { claimOnly: true }]]
  const REPLY_STAMPS: Array<[string, string]> = [
    ['占位气泡之前 5 秒（客户端时钟偏快）', '2026-01-01T10:04:58+08:00'],
    ['占位气泡之后 3 秒', '2026-01-01T10:05:06+08:00'],
  ]
  const POSITIONAL_CASES = MODES.flatMap(([mode, options]) =>
    REPLY_STAMPS.map(([when, ts]) => [mode, when, options, ts] as const))

  it.each(POSITIONAL_CASES)('位置配对（%s）：回复的时间戳在%s，也原地升级待对账的占位气泡', (_mode, _when, options, replyTs) => {
    const merged = mergeServerHistory(stoppedTurn(), persistedTurn(replyTs), toEntry, options)

    expect(merged.entries).toHaveLength(2)
    expect(merged.entries[1].eventId).toBe('evt_b')
    expect(merged.entries[1].incomplete).toBe(true)
    expect(merged.entries[1].awaitingReconcile).toBeUndefined()
  })

  it('配对键也可以是 event_id：语音用户消息只有 eventId，没有发送幂等键', () => {
    const local = [
      entry({ role: 'user', content: '语音问题', eventId: 'evt_u', timestamp: '2026-01-01T10:05:00+08:00' }),
      entry({
        role: 'assistant', content: '说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:05:03+08:00',
      }),
    ]
    const snapshot = [
      serverMessage({ role: 'user', content: '语音问题', event_id: 'evt_u', ts: '2026-01-01T10:04:50+08:00' }),
      serverMessage({
        role: 'assistant', content: '说到一半', event_id: 'evt_b', ts: '2026-01-01T10:04:58+08:00', incomplete: true,
      }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry, { claimOnly: true })

    expect(merged.entries.map((item) => item.eventId)).toEqual(['evt_u', 'evt_b'])
  })

  it('只认领配对用户消息之后的第一条回复：同一回合后面的 assistant 消息不顶替，整段合并里追加为新气泡', () => {
    const snapshot = [
      ...persistedTurn('2026-01-01T10:04:58+08:00'),
      serverMessage({ role: 'assistant', content: '后续补充', event_id: 'evt_c', ts: '2026-01-01T10:05:30+08:00' }),
    ]

    const full = mergeServerHistory(stoppedTurn(), snapshot, toEntry)
    expect(full.entries.map((item) => item.eventId)).toEqual(['evt_u', 'evt_b', 'evt_c'])
    expect(full.entries[1].content).toBe('说到一半')

    const claimOnly = mergeServerHistory(stoppedTurn(), snapshot, toEntry, { claimOnly: true })
    expect(claimOnly.entries.map((item) => item.eventId)).toEqual([undefined, 'evt_b'])
  })

  it('回复被下一条用户消息隔断：别的回合的 assistant 消息不认领，哪怕时间戳更晚；成功快照里没有回复则收口', () => {
    const snapshot = [
      serverMessage({
        role: 'user', content: '继续讲讲', event_id: 'evt_u', client_message_id: 'cmid-1',
        ts: '2026-01-01T10:04:50+08:00',
      }),
      serverMessage({ role: 'user', content: '他端后来的提问', event_id: 'evt_u2', ts: '2026-01-01T10:06:00+08:00' }),
      serverMessage({ role: 'assistant', content: '他端那轮的回答', event_id: 'evt_a2', ts: '2026-01-01T10:06:30+08:00' }),
    ]

    const merged = mergeServerHistory(stoppedTurn(), snapshot, toEntry, { claimOnly: true, snapshotSeq: 1 })

    expect(merged.entries.map((item) => item.eventId)).toEqual([undefined, undefined])
    expect(merged.entries[1].content).toBe('说到一半')
    expect(merged.entries[1].awaitingReconcile).toBeUndefined() // 收口：这一轮没有落账回复
  })

  it('两个待对账气泡各认各的回复：位置优先于时间戳（服务端时钟偏快几秒时回复不串）', () => {
    const local = [
      entry({ role: 'user', content: '问题一', clientMessageId: 'cmid-1', timestamp: '2026-01-01T10:00:00+08:00' }),
      entry({
        role: 'assistant', content: '回答一说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:00:02+08:00',
      }),
      entry({ role: 'user', content: '问题二', clientMessageId: 'cmid-2', timestamp: '2026-01-01T10:00:08+08:00' }),
      entry({
        role: 'assistant', content: '回答二说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:00:10+08:00',
      }),
    ]
    // 服务端时钟快 8 秒：第一轮回复的时间戳（10:00:13）晚于第二轮占位气泡（10:00:10）
    const snapshot = [
      serverMessage({
        role: 'user', content: '问题一', event_id: 'evt_u1', client_message_id: 'cmid-1', ts: '2026-01-01T10:00:08+08:00',
      }),
      serverMessage({
        role: 'assistant', content: '回答一说到一半', event_id: 'evt_a1', ts: '2026-01-01T10:00:13+08:00',
        incomplete: true,
      }),
      serverMessage({
        role: 'user', content: '问题二', event_id: 'evt_u2', client_message_id: 'cmid-2', ts: '2026-01-01T10:00:16+08:00',
      }),
      serverMessage({
        role: 'assistant', content: '回答二说到一半', event_id: 'evt_a2', ts: '2026-01-01T10:00:28+08:00',
        incomplete: true,
      }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry, { claimOnly: true })

    expect(merged.entries.map((item) => item.eventId)).toEqual([undefined, 'evt_a1', undefined, 'evt_a2'])
    expect(merged.entries[1].content).toBe('回答一说到一半')
    expect(merged.entries[3].content).toBe('回答二说到一半')
  })

  const AWAITING = entry({
    role: 'assistant', content: '说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:05:03+08:00',
  })
  const UNPAIRED: Array<[string, TestEntry[]]> = [
    ['占位气泡之前没有用户条目', [AWAITING]],
    ['前面的用户条目没有可用的配对键', [
      entry({ role: 'user', content: '语音', timestamp: '2026-01-01T10:05:00+08:00' }), AWAITING,
    ]],
    ['配对用户消息不在这份快照里', [
      entry({ role: 'user', content: '别的问题', clientMessageId: 'cmid-9', timestamp: '2026-01-01T10:05:00+08:00' }),
      AWAITING,
    ]],
  ]

  it.each(UNPAIRED)('配对未知（%s）：回退到时间戳规则，回复晚于占位气泡才认领', (_label, local) => {
    const reply = (ts: string): ServerHistoryMessage[] => [
      serverMessage({ role: 'assistant', content: '说到一半', event_id: 'evt_b', ts, incomplete: true }),
    ]

    const after = mergeServerHistory(local, reply('2026-01-01T10:05:06+08:00'), toEntry, { claimOnly: true })
    expect(after.entries[local.length - 1].eventId).toBe('evt_b')

    const before = mergeServerHistory(local, reply('2026-01-01T10:04:58+08:00'), toEntry, { claimOnly: true })
    expect(before.changed).toBe(false)
  })

  it('占位气泡前面还隔着本地才有的 assistant 气泡：前面的用户消息属于更早的回合，配对不可信，回退到时间戳规则', () => {
    const local = [
      entry({
        role: 'user', content: '上一个问题', eventId: 'evt_u1', clientMessageId: 'cmid-1',
        timestamp: '2026-01-01T10:00:00+08:00',
      }),
      entry({ role: 'assistant', content: '上一轮的回答', timestamp: '2026-01-01T10:00:10+08:00' }),
      entry({
        role: 'assistant', content: '他端那轮说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:05:00+08:00',
      }),
    ]
    const snapshot = [
      serverMessage({
        role: 'user', content: '上一个问题', event_id: 'evt_u1', client_message_id: 'cmid-1',
        ts: '2026-01-01T10:00:00+08:00',
      }),
      serverMessage({ role: 'assistant', content: '上一轮的回答', event_id: 'evt_a1', ts: '2026-01-01T10:00:12+08:00' }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry, { claimOnly: true })

    expect(merged.changed).toBe(false) // 上一轮的回复不能顶替这条占位气泡
    expect(merged.entries[2].content).toBe('他端那轮说到一半')
  })

  it('同一回合里已经在窗里的 assistant 消息不算「第一条回复」：认领它之后尚未出现的那条（接力后续轮）', () => {
    const local = [
      entry({
        role: 'user', content: '帮我查一下', eventId: 'evt_u', clientMessageId: 'cmid-1',
        timestamp: '2026-01-01T10:05:00+08:00',
      }),
      entry({ role: 'assistant', content: '第一段回答', eventId: 'evt_a1', timestamp: '2026-01-01T10:05:20+08:00' }),
      entry({
        role: 'assistant', content: '后续轮说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:05:30+08:00',
      }),
    ]
    const snapshot = [
      serverMessage({
        role: 'user', content: '帮我查一下', event_id: 'evt_u', client_message_id: 'cmid-1',
        ts: '2026-01-01T10:05:00+08:00',
      }),
      serverMessage({ role: 'assistant', content: '第一段回答', event_id: 'evt_a1', ts: '2026-01-01T10:05:20+08:00' }),
      serverMessage({
        role: 'assistant', content: '后续轮说到一半', event_id: 'evt_a2', ts: '2026-01-01T10:05:25+08:00',
        incomplete: true,
      }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry, { claimOnly: true })

    expect(merged.entries.map((item) => item.eventId)).toEqual(['evt_u', 'evt_a1', 'evt_a2'])
    expect(merged.entries[2].incomplete).toBe(true)
  })

  // ── 回复的选择：配对用户消息之后、下一条用户消息之前这一段里，主动消息（proactive）不是
  //    回复；被停止/中断的回合落账的回复带 incomplete，排在它前面的别的 assistant 消息
  //    （例如用户的回合在等会话锁期间落账的接力投递）不顶替它；段里没有 incomplete 时取
  //    第一条（停止与正常收尾赛跑、失败提示） ──

  const USER_EVT = serverMessage({
    role: 'user', content: '继续讲讲', event_id: 'evt_u', client_message_id: 'cmid-1',
    ts: '2026-01-01T10:04:50+08:00',
  })
  const PROACTIVE = serverMessage({
    role: 'assistant', content: '主动提醒', event_id: 'evt_p', ts: '2026-01-01T10:05:01+08:00',
    proactive: true,
  })
  const RELAY = serverMessage({
    role: 'assistant', content: '接力投递', event_id: 'evt_x', ts: '2026-01-01T10:05:02+08:00',
    proactive: false,
  })
  const INCOMPLETE = serverMessage({
    role: 'assistant', content: '说到一半', event_id: 'evt_r', ts: '2026-01-01T10:05:06+08:00',
    proactive: false, incomplete: true,
  })
  const NORMAL = serverMessage({
    role: 'assistant', content: '完整的回答', event_id: 'evt_a', ts: '2026-01-01T10:05:04+08:00',
    proactive: false,
  })

  const REPLY_RUNS: Array<[string, ServerHistoryMessage[]]> = [
    ['主动消息排在它前面', [PROACTIVE, INCOMPLETE]],
    ['接力投递的消息排在它前面', [RELAY, INCOMPLETE]],
    ['主动消息与接力投递的消息都排在它前面', [PROACTIVE, RELAY, INCOMPLETE]],
  ]
  const REPLY_RUN_CASES = MODES.flatMap(([mode, options]) =>
    REPLY_RUNS.map(([what, run]) => [mode, what, options, run] as const))

  it.each(REPLY_RUN_CASES)('回复的选择（%s）：%s，认领的仍是带未完成标记的那条', (_mode, _what, options, run) => {
    const merged = mergeServerHistory(stoppedTurn(), [USER_EVT, ...run], toEntry, options)

    expect(merged.entries[1].eventId).toBe('evt_r')
    expect(merged.entries[1].incomplete).toBe(true)
    expect(merged.entries[1].awaitingReconcile).toBeUndefined()
  })

  it('回复的选择：没有带未完成标记的回复时取第一条（停止与正常收尾赛跑）', () => {
    const second = serverMessage({
      role: 'assistant', content: '补充', event_id: 'evt_b', ts: '2026-01-01T10:05:05+08:00', proactive: false,
    })
    for (const [, options] of MODES) {
      const merged = mergeServerHistory(stoppedTurn(), [USER_EVT, NORMAL, second], toEntry, options)

      expect(merged.entries[1].eventId).toBe('evt_a')
      expect(merged.entries[1].content).toBe('完整的回答')
      expect(merged.entries[1].incomplete).toBeUndefined()
    }
  })

  it.each(MODES)('回复的选择（%s）：这一段里只有主动消息 = 这一轮没有回复，它不顶替占位气泡；有别的 assistant 消息时取那一条', (_mode, options) => {
    const none = mergeServerHistory(stoppedTurn(), [USER_EVT, PROACTIVE], toEntry, { ...options, snapshotSeq: 1 })
    expect(none.entries[1].eventId).toBeUndefined()
    expect(none.entries[1].content).toBe('说到一半')
    expect(none.entries[1].awaitingReconcile).toBeUndefined() // 成功快照里这一轮没有回复：收口

    const fallback = mergeServerHistory(stoppedTurn(), [USER_EVT, PROACTIVE, NORMAL], toEntry, options)
    expect(fallback.entries[1].eventId).toBe('evt_a')
  })

  it.each(MODES)('回复的选择（%s）：优先认领未完成回复只在本回合内找，下一条用户消息之后别的回合的不算', (_mode, options) => {
    const snapshot = [
      USER_EVT,
      NORMAL,
      serverMessage({ role: 'user', content: '他端后来的提问', event_id: 'evt_u2', ts: '2026-01-01T10:06:00+08:00' }),
      serverMessage({
        role: 'assistant', content: '他端那轮说到一半', event_id: 'evt_a2', ts: '2026-01-01T10:06:10+08:00',
        incomplete: true,
      }),
    ]

    const merged = mergeServerHistory(stoppedTurn(), snapshot, toEntry, options)

    expect(merged.entries[1].eventId).toBe('evt_a')
  })

  it('应答经过 normalizeMessageList 之后同样成立：后端每条消息都带 proactive 布尔键，归一层不能把它丢掉', () => {
    // 回复没有 incomplete：能把主动消息挡在外面的只有 proactive 标记本身
    const wire = [
      { event_id: 'evt_u', ts: '2026-01-01T10:04:50+08:00', role: 'user', content: '继续讲讲', channel: 'web',
        model: null, proactive: false, client_message_id: 'cmid-1' },
      { event_id: 'evt_p', ts: '2026-01-01T10:05:01+08:00', role: 'assistant', content: '主动提醒', channel: 'web',
        model: null, proactive: true },
      { event_id: 'evt_a', ts: '2026-01-01T10:05:04+08:00', role: 'assistant', content: '完整的回答', channel: 'web',
        model: 'm', proactive: false },
    ]

    const merged = mergeServerHistory(stoppedTurn(), normalizeMessageList(wire), toEntry, { claimOnly: true })

    expect(merged.entries.map((item) => item.eventId)).toEqual([undefined, 'evt_a'])
  })

  it.each(MODES)('回复的选择（%s）：没有未完成回复时，已经在窗里的 assistant 消息也不算第一条（接力后续轮与正常收尾赛跑）', (_mode, options) => {
    const local = [
      entry({
        role: 'user', content: '继续讲讲', eventId: 'evt_u', clientMessageId: 'cmid-1',
        timestamp: '2026-01-01T10:05:00+08:00',
      }),
      entry({ role: 'assistant', content: '完整的回答', eventId: 'evt_a', timestamp: '2026-01-01T10:05:04+08:00' }),
      entry({
        role: 'assistant', content: '后续轮说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:05:30+08:00',
      }),
    ]
    const snapshot = [
      USER_EVT,
      NORMAL,
      serverMessage({ role: 'assistant', content: '后续轮的完整回答', event_id: 'evt_b', ts: '2026-01-01T10:05:31+08:00' }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry, options)

    expect(merged.entries.map((item) => item.eventId)).toEqual(['evt_u', 'evt_a', 'evt_b'])
    expect(merged.entries[2].content).toBe('后续轮的完整回答')
  })

  it.each([
    ['流式中的占位气泡', { streaming: true }],
    ['待对账的占位气泡', { awaitingReconcile: 0 }],
  ] as Array<[string, Partial<TestEntry>]>)('原地升级时沿用%s上只存在于本地的部分（工具调用卡、知识引用）', (_kind, state) => {
    const toolCalls = [{ id: 'call_1', tool_name: 'recall', args: '{}', open: true }]
    const citations = [{ source: 'knowledge', filename: 'notes.md' }]
    const placeholder = entry({
      role: 'assistant', content: '前几个字', timestamp: '2026-01-01T10:05:00+08:00', toolCalls, citations, ...state,
    })

    const merged = mergeServerHistory(
      [placeholder],
      [serverMessage({
        role: 'assistant', content: '完整回复', event_id: 'evt_a', ts: '2026-01-01T10:05:30+08:00', incomplete: true,
      })],
      toEntry,
    )

    const upgraded = merged.entries[0]
    expect(upgraded.content).toBe('完整回复')
    expect(upgraded.eventId).toBe('evt_a')
    expect(upgraded.incomplete).toBe(true)
    expect(upgraded.toolCalls).toBe(toolCalls)
    expect(upgraded.citations).toBe(citations)
  })

  // ── 失败提示：后面某一轮模型调用失败、前面几轮已向用户展示过文字时，后端先把已展示的文字
  //    按 incomplete 落账，紧接着落一条失败提示（消息视图带 execution_failed:true；没有任何流式帧
  //    带它，它只会来自快照）。占位气泡认领的回复之后紧跟着的失败提示一并就位在它后面：只认领
  //    模式也要放（否则全局时间线窗永远看不到它），整段合并里不能再另行追加到末尾 ──

  const NOTICE_TEXT = '【系统提示】模型调用失败'
  const NOTICE = serverMessage({
    role: 'assistant', content: NOTICE_TEXT, event_id: 'evt_n', ts: '2026-01-01T10:05:07+08:00',
    proactive: false, execution_failed: true,
  })
  const NOTICE_2 = serverMessage({
    role: 'assistant', content: NOTICE_TEXT, event_id: 'evt_n2', ts: '2026-01-01T10:05:08+08:00',
    proactive: false, execution_failed: true,
  })
  /** 只认领模式不配对乐观用户条（eventId 保持缺席），整段合并会把它升级成 evt_u。 */
  const userIdIn = (options: MergeOptions): string | undefined => (options.claimOnly ? undefined : 'evt_u')

  it.each(MODES)('失败提示（%s）：认领未完成回复之后，紧跟着的失败提示一并就位在它后面，只出现一次', (_mode, options) => {
    const merged = mergeServerHistory(stoppedTurn(), [USER_EVT, INCOMPLETE, NOTICE], toEntry, options)

    expect(merged.changed).toBe(true)
    expect(merged.entries.map((item) => item.eventId)).toEqual([userIdIn(options), 'evt_r', 'evt_n'])
    expect(merged.entries[1]).toMatchObject({ content: '说到一半', incomplete: true })
    expect(merged.entries[1].awaitingReconcile).toBeUndefined()
    expect(merged.entries[2]).toMatchObject({ content: NOTICE_TEXT })
    expect(merged.entries[2].incomplete).toBeUndefined()
  })

  it.each(MODES)('失败提示（%s）：未完成回复前面还排着接力投递的消息：认领的仍是未完成回复，失败提示紧跟在它后面', (_mode, options) => {
    const merged = mergeServerHistory(stoppedTurn(), [USER_EVT, RELAY, INCOMPLETE, NOTICE], toEntry, options)

    const ids = merged.entries.map((item) => item.eventId)
    expect(ids.indexOf('evt_r')).toBeGreaterThan(0)
    expect(ids.indexOf('evt_n')).toBe(ids.indexOf('evt_r') + 1)
    expect(ids.filter((id) => id === 'evt_n')).toHaveLength(1)
    // 接力投递的消息：只认领模式不追加；整段合并按既有规则追加一次（它的位置不在这里断言）
    expect(ids.filter((id) => id === 'evt_x')).toHaveLength(options.claimOnly ? 0 : 1)
    if (options.claimOnly) expect(ids).toEqual([undefined, 'evt_r', 'evt_n'])
  })

  it.each(MODES)('失败提示（%s）：失败之后用户在本地又发了一条：它仍排在失败提示之后', (_mode, options) => {
    const later = entry({
      role: 'user', content: '再试一次', clientMessageId: 'cmid-2', timestamp: '2026-01-01T10:06:00+08:00',
    })

    const merged = mergeServerHistory([...stoppedTurn(), later], [USER_EVT, INCOMPLETE, NOTICE], toEntry, options)

    expect(merged.entries.map((item) => item.content)).toEqual(['继续讲讲', '说到一半', NOTICE_TEXT, '再试一次'])
  })

  it('失败提示（整段合并）：失败之后发的那条用户消息已经落账：就地升级，仍排在失败提示之后', () => {
    const later = entry({
      role: 'user', content: '再试一次', clientMessageId: 'cmid-2', timestamp: '2026-01-01T10:06:00+08:00',
    })
    const snapshot = [
      USER_EVT,
      INCOMPLETE,
      NOTICE,
      serverMessage({
        role: 'user', content: '再试一次', event_id: 'evt_u2', client_message_id: 'cmid-2',
        ts: '2026-01-01T10:06:01+08:00',
      }),
    ]

    const merged = mergeServerHistory([...stoppedTurn(), later], snapshot, toEntry)

    expect(merged.entries.map((item) => item.eventId)).toEqual(['evt_u', 'evt_r', 'evt_n', 'evt_u2'])
  })

  it.each(MODES)('失败提示（%s）：失败提示已经在窗里（按 event_id）：不重复就位', (_mode, options) => {
    const shown = entry({
      role: 'assistant', content: NOTICE_TEXT, eventId: 'evt_n', timestamp: '2026-01-01T10:05:07+08:00',
    })

    const merged = mergeServerHistory([...stoppedTurn(), shown], [USER_EVT, INCOMPLETE, NOTICE], toEntry, options)

    expect(merged.entries.map((item) => item.eventId)).toEqual([userIdIn(options), 'evt_r', 'evt_n'])
    expect(merged.entries[2]).toBe(shown)
  })

  it.each(MODES)('失败提示（%s）：第一轮就失败，服务端只落失败提示、没有未完成回复：失败提示认领占位气泡', (_mode, options) => {
    const merged = mergeServerHistory(stoppedTurn(), [USER_EVT, NOTICE], toEntry, options)

    expect(merged.entries.map((item) => item.eventId)).toEqual([userIdIn(options), 'evt_n'])
    expect(merged.entries[1].content).toBe(NOTICE_TEXT)
  })

  // 流式中的占位气泡：run_state 帧随断线丢失时，失败的那一轮仍标着流式，没有转成待对账。它被时间戳
  // 规则认领时，失败提示同样随它就位（没有任何流式帧带失败提示，就位不会与别的来源重复）
  const STREAMING_HALF = entry({
    role: 'assistant', content: '说到一半', streaming: true, timestamp: '2026-01-01T10:05:03+08:00',
  })

  it.each(MODES)('失败提示（%s）：被认领的是流式中的占位气泡（run_state 帧丢了，没转成待对账）：失败提示同样随它就位', (_mode, options) => {
    const merged = mergeServerHistory(
      [stoppedTurn()[0], STREAMING_HALF], [USER_EVT, INCOMPLETE, NOTICE], toEntry, options,
    )

    expect(merged.entries.map((item) => item.eventId)).toEqual([userIdIn(options), 'evt_r', 'evt_n'])
    expect(merged.entries[1].streaming).toBe(false)
    expect(merged.settledStreaming).toBe(true) // 认领的是活的流式气泡：运行态按完成收口，既有语义
  })

  it.each(MODES)('失败提示（%s）：占位气泡仍在流式，失败之后用户在本地又发了一条：失败提示紧跟在回复后面，排在那条之前', (_mode, options) => {
    const later = entry({
      role: 'user', content: '再试一次', clientMessageId: 'cmid-2', timestamp: '2026-01-01T10:06:00+08:00',
    })

    const merged = mergeServerHistory(
      [stoppedTurn()[0], STREAMING_HALF, later], [USER_EVT, INCOMPLETE, NOTICE], toEntry, options,
    )

    expect(merged.entries.map((item) => item.content)).toEqual(['继续讲讲', '说到一半', NOTICE_TEXT, '再试一次'])
    expect(merged.entries.map((item) => item.eventId)).toEqual([userIdIn(options), 'evt_r', 'evt_n', undefined])
  })

  it.each(MODES)('失败提示（%s）：同一份快照再合并一次没有任何变化，失败提示不会再放第二遍', (_mode, options) => {
    const snapshot = [USER_EVT, INCOMPLETE, NOTICE]
    const first = mergeServerHistory(stoppedTurn(), snapshot, toEntry, options)

    const second = mergeServerHistory(first.entries, snapshot, toEntry, options)

    expect(second.changed).toBe(false)
    expect(second.entries).toEqual(first.entries)
  })

  const OTHER_USER = serverMessage({
    role: 'user', content: '他端后来的提问', event_id: 'evt_u3', ts: '2026-01-01T10:06:00+08:00',
  })

  it.each([
    ['两条连续的失败提示都跟着放', [INCOMPLETE, NOTICE, NOTICE_2], [undefined, 'evt_r', 'evt_n', 'evt_n2']],
    ['隔着一条别的 assistant 消息的失败提示不算「紧跟」', [INCOMPLETE, RELAY, NOTICE], [undefined, 'evt_r']],
    ['隔着下一条用户消息的失败提示属于别的回合，不放', [INCOMPLETE, OTHER_USER, NOTICE], [undefined, 'evt_r']],
  ] as Array<[string, ServerHistoryMessage[], Array<string | undefined>]>)('失败提示（只认领）：%s', (_label, tail, expected) => {
    const merged = mergeServerHistory(stoppedTurn(), [USER_EVT, ...tail], toEntry, { claimOnly: true })

    expect(merged.entries.map((item) => item.eventId)).toEqual(expected)
  })

  it.each(MODES)('失败提示（%s）：两轮都失败、两个占位气泡各认各的：各自的失败提示跟在各自的回复后面', (_mode, options) => {
    const local = [
      entry({ role: 'user', content: '问题一', clientMessageId: 'cmid-1', timestamp: '2026-01-01T10:00:00+08:00' }),
      entry({
        role: 'assistant', content: '回答一说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:00:02+08:00',
      }),
      entry({ role: 'user', content: '问题二', clientMessageId: 'cmid-2', timestamp: '2026-01-01T10:00:08+08:00' }),
      entry({
        role: 'assistant', content: '回答二说到一半', awaitingReconcile: 0, timestamp: '2026-01-01T10:00:10+08:00',
      }),
    ]
    const turn = (n: number, second: number): ServerHistoryMessage[] => [
      serverMessage({
        role: 'user', content: `问题${n === 1 ? '一' : '二'}`, event_id: `evt_u${n}`, client_message_id: `cmid-${n}`,
        ts: `2026-01-01T10:00:0${second}+08:00`,
      }),
      serverMessage({
        role: 'assistant', content: `回答${n === 1 ? '一' : '二'}说到一半`, event_id: `evt_a${n}`,
        ts: `2026-01-01T10:00:0${second + 1}+08:00`, incomplete: true,
      }),
      serverMessage({
        role: 'assistant', content: NOTICE_TEXT, event_id: `evt_f${n}`, ts: `2026-01-01T10:00:0${second + 2}+08:00`,
        execution_failed: true,
      }),
    ]

    const merged = mergeServerHistory(local, [...turn(1, 0), ...turn(2, 5)], toEntry, options)

    expect(merged.entries.map((item) => item.eventId)).toEqual(options.claimOnly
      ? [undefined, 'evt_a1', 'evt_f1', undefined, 'evt_a2', 'evt_f2']
      : ['evt_u1', 'evt_a1', 'evt_f1', 'evt_u2', 'evt_a2', 'evt_f2'])
  })

  it('失败提示经过 normalizeMessageList 之后同样成立：归一层只在 execution_failed 为 true 时透传这个键', () => {
    const wire = [
      { event_id: 'evt_u', ts: '2026-01-01T10:04:50+08:00', role: 'user', content: '继续讲讲', channel: 'web',
        model: null, proactive: false, client_message_id: 'cmid-1' },
      { event_id: 'evt_r', ts: '2026-01-01T10:05:06+08:00', role: 'assistant', content: '说到一半', channel: 'web',
        model: 'm', proactive: false, incomplete: true },
      { event_id: 'evt_n', ts: '2026-01-01T10:05:07+08:00', role: 'assistant', content: NOTICE_TEXT, channel: 'web',
        model: null, proactive: false, execution_failed: true },
      { event_id: 'evt_z', ts: '2026-01-01T10:05:08+08:00', role: 'assistant', content: '普通回复', channel: 'web',
        model: 'm', proactive: false, execution_failed: false },
    ]

    const messages = normalizeMessageList(wire)

    expect(messages.map((message) => 'execution_failed' in message)).toEqual([false, false, true, false])
    expect(messages[2].execution_failed).toBe(true)
    const merged = mergeServerHistory(stoppedTurn(), messages.slice(0, 3), toEntry, { claimOnly: true })
    expect(merged.entries.map((item) => item.eventId)).toEqual([undefined, 'evt_r', 'evt_n'])
  })

  // ── 本地已完成回复（localReply）：成功收尾后本地气泡还没有 eventId，快照里的
  //    权威回复必须原地认领；不能只靠相邻用户消息的配对键或时间戳（客户端时钟可能更快）──

  it('localReply 纯位置配对：前一条用户无键时按内容在快照里定位并原地升级，服务端时间更早也不重复', () => {
    const local = [
      entry({ role: 'user', content: '无键问题', timestamp: '2026-01-01T10:00:05+08:00' }),
      entry({
        role: 'assistant', content: '完整回答', localReply: true,
        timestamp: '2026-01-01T10:00:10+08:00',
      }),
    ]
    const snapshot = [
      serverMessage({ role: 'user', content: '无键问题', event_id: 'evt_u', ts: '2026-01-01T10:00:04+08:00' }),
      serverMessage({ role: 'assistant', content: '完整回答', event_id: 'evt_a', ts: '2026-01-01T10:00:06+08:00' }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry)

    expect(merged.entries.map((item) => item.content)).toEqual(['无键问题', '完整回答'])
    expect(merged.entries.map((item) => item.eventId)).toEqual(['evt_u', 'evt_a'])
    expect(merged.entries[1].localReply).toBeUndefined()
  })

  it('localReply 他端回合：没有本地用户消息时以最近已知条目为快照锚点认领回复（时间更早也按位置）', () => {
    const local = [
      entry({ role: 'assistant', content: '上一轮回答', eventId: 'evt_prev', timestamp: '2026-01-01T09:59:00+08:00' }),
      entry({
        role: 'assistant', content: '他端完整回答', localReply: true,
        timestamp: '2026-01-01T10:00:10+08:00',
      }),
    ]
    const snapshot = [
      serverMessage({ role: 'assistant', content: '上一轮回答', event_id: 'evt_prev', ts: '2026-01-01T09:59:00+08:00' }),
      serverMessage({ role: 'user', content: '他端提问', event_id: 'evt_remote_u', ts: '2026-01-01T10:00:04+08:00' }),
      serverMessage({ role: 'assistant', content: '他端完整回答', event_id: 'evt_remote_a', ts: '2026-01-01T10:00:06+08:00' }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry)

    expect(merged.entries.map((item) => item.content)).toEqual(['上一轮回答', '他端提问', '他端完整回答'])
    expect(merged.entries.map((item) => item.eventId)).toEqual(['evt_prev', 'evt_remote_u', 'evt_remote_a'])
  })

  it('localReply 时间戳目标：没有位置线索时按时间戳认领服务端回复', () => {
    const local = [
      entry({
        role: 'assistant', content: '完整回答', localReply: true,
        timestamp: '2026-01-01T10:00:05+08:00',
      }),
    ]
    const snapshot = [
      serverMessage({ role: 'assistant', content: '完整回答', event_id: 'evt_a', ts: '2026-01-01T10:00:06+08:00' }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry)

    expect(merged.entries).toHaveLength(1)
    expect(merged.entries[0].eventId).toBe('evt_a')
    expect(merged.entries[0].localReply).toBeUndefined()
  })


  it('localReply 配对的本地用户之后先出现他端新用户：不认领 null，改按位置认领新用户之后的回复', () => {
    const local = [
      entry({ role: 'user', content: 'U0', eventId: 'evt_u0', timestamp: '2026-01-01T10:00:00+08:00' }),
      entry({ role: 'assistant', content: 'A0', eventId: 'evt_a0', timestamp: '2026-01-01T10:00:01+08:00' }),
      entry({
        role: 'assistant', content: 'B答', localReply: true,
        timestamp: '2026-01-01T10:00:10+08:00',
      }),
    ]
    const snapshot = [
      serverMessage({ role: 'user', content: 'U0', event_id: 'evt_u0', ts: '2026-01-01T10:00:00+08:00' }),
      serverMessage({ role: 'assistant', content: 'A0', event_id: 'evt_a0', ts: '2026-01-01T10:00:01+08:00' }),
      serverMessage({ role: 'user', content: 'B用户', event_id: 'evt_bu', ts: '2026-01-01T10:00:05+08:00' }),
      serverMessage({ role: 'assistant', content: 'B答', event_id: 'evt_ba', ts: '2026-01-01T10:00:06+08:00' }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry)

    expect(merged.entries.map((item) => item.content)).toEqual(['U0', 'A0', 'B用户', 'B答'])
    expect(merged.entries.map((item) => item.eventId)).toEqual(['evt_u0', 'evt_a0', 'evt_bu', 'evt_ba'])
    expect(merged.entries.filter((item) => item.content === 'B答')).toHaveLength(1)
  })

  it('localReply 不跨过他端新用户误认旧回复：取锚点之后最后一条未认领用户消息的回复', () => {
    const local = [
      entry({ role: 'user', content: 'U0', eventId: 'evt_u0', timestamp: '2026-01-01T10:00:00+08:00' }),
      entry({ role: 'assistant', content: 'A0', eventId: 'evt_a0', timestamp: '2026-01-01T10:00:01+08:00' }),
      entry({
        role: 'assistant', content: 'C答', localReply: true,
        timestamp: '2026-01-01T10:00:20+08:00',
      }),
    ]
    const snapshot = [
      serverMessage({ role: 'user', content: 'U0', event_id: 'evt_u0', ts: '2026-01-01T10:00:00+08:00' }),
      serverMessage({ role: 'assistant', content: 'A0', event_id: 'evt_a0', ts: '2026-01-01T10:00:01+08:00' }),
      serverMessage({ role: 'user', content: 'B用户', event_id: 'evt_bu', ts: '2026-01-01T10:00:05+08:00' }),
      serverMessage({ role: 'assistant', content: 'B答', event_id: 'evt_ba', ts: '2026-01-01T10:00:06+08:00' }),
      serverMessage({ role: 'user', content: 'C用户', event_id: 'evt_cu', ts: '2026-01-01T10:00:15+08:00' }),
      serverMessage({ role: 'assistant', content: 'C答', event_id: 'evt_ca', ts: '2026-01-01T10:00:16+08:00' }),
    ]

    const merged = mergeServerHistory(local, snapshot, toEntry, { claimOnly: true })

    expect(merged.entries[2].eventId).toBe('evt_ca')
    expect(merged.entries[2].content).toBe('C答')
    expect(merged.entries.some((item) => item.eventId === 'evt_ba')).toBe(false)
  })

})
