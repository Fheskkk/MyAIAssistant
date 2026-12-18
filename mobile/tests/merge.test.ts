import { describe, expect, it } from 'vitest'

import { mergeTranscript } from '../src/core/merge'
import type { WireMessage } from '../src/api/normalize'
import type { OutboxEntry } from '../src/core/outbox'

function message(partial: Partial<WireMessage> & { eventId: string }): WireMessage {
  return {
    ts: '2026-01-01T10:00:00+08:00',
    role: 'user',
    content: '',
    ...partial,
  }
}

function pending(partial: Partial<OutboxEntry> & { clientMessageId: string }): OutboxEntry {
  return {
    sessionId: 's1',
    text: '',
    createdAt: '2026-01-01T10:00:00+08:00',
    attempts: 0,
    state: 'pending',
    ...partial,
  }
}

describe('mergeTranscript', () => {
  it('服务端消息按序展示，事件键稳定', () => {
    const entries = mergeTranscript(
      [
        message({ eventId: 'evt_1', role: 'user', content: '你好' }),
        message({ eventId: 'evt_2', role: 'assistant', content: '你好呀' }),
      ],
      [],
      null,
    )

    expect(entries.map((entry) => entry.key)).toEqual(['evt:evt_1', 'evt:evt_2'])
    expect(entries.map((entry) => entry.role)).toEqual(['user', 'assistant'])
  })

  it('待发条目与快照幂等键命中时隐藏（去重），未命中显示发送中', () => {
    const entries = mergeTranscript(
      [message({ eventId: 'evt_1', role: 'user', content: '已落账', clientMessageId: 'cid-1' })],
      [
        pending({ clientMessageId: 'cid-1', text: '已落账' }),
        pending({ clientMessageId: 'cid-2', text: '还在队列' }),
      ],
      null,
    )

    expect(entries).toHaveLength(2)
    expect(entries[1].key).toBe('cmid:cid-2')
    expect(entries[1].outboxState).toBe('pending')
  })

  it('failed 条目显示失败态，sent 条目隐藏（等待快照）', () => {
    const entries = mergeTranscript(
      [],
      [
        pending({ clientMessageId: 'cid-fail', text: '失败', state: 'failed' }),
        pending({ clientMessageId: 'cid-sent', text: '已发', state: 'sent' }),
      ],
      null,
    )

    expect(entries).toHaveLength(1)
    expect(entries[0].outboxState).toBe('failed')
  })

  it('流式草稿恒在末尾并标记 streaming；空白草稿不渲染', () => {
    const entries = mergeTranscript(
      [message({ eventId: 'evt_1', content: '问' })],
      [pending({ clientMessageId: 'cid-1', text: '待发' })],
      '正在输入',
    )

    expect(entries.map((entry) => entry.role)).toEqual(['user', 'user', 'assistant'])
    expect(entries[2]).toMatchObject({ key: 'stream', streaming: true, content: '正在输入' })

    const empty = mergeTranscript([], [], '   ')
    expect(empty).toEqual([])
  })

  it('服务端消息透传 incomplete；流式草稿按调用方传入的标记渲染', () => {
    const withServerFlag = mergeTranscript(
      [message({ eventId: 'evt_1', role: 'assistant', content: '残篇', incomplete: true })],
      [],
      null,
    )
    expect(withServerFlag[0]).toMatchObject({ incomplete: true })

    const withoutFlag = mergeTranscript(
      [message({ eventId: 'evt_2', role: 'assistant', content: '正常' })],
      [],
      null,
    )
    expect(withoutFlag[0].incomplete).toBeUndefined()

    const draftMarked = mergeTranscript([], [], '草稿', true)
    expect(draftMarked[0]).toMatchObject({ key: 'stream', incomplete: true })

    const draftUnmarked = mergeTranscript([], [], '草稿', false)
    expect(draftUnmarked[0].incomplete).toBeUndefined()
  })

  it('已停止的未完成草稿不再打字（streaming 为 false），且排在待发条目之前；进行中的草稿仍在最后', () => {
    const outbox = [pending({ clientMessageId: 'cid-1', text: '停止之后才发的' })]

    const stopped = mergeTranscript([], outbox, '半句', true)
    expect(stopped.map((entry) => entry.key)).toEqual(['stream', 'cmid:cid-1'])
    expect(stopped[0]).toMatchObject({ streaming: false, incomplete: true })

    const live = mergeTranscript([], outbox, '半句', false)
    expect(live.map((entry) => entry.key)).toEqual(['cmid:cid-1', 'stream'])
    expect(live[1]).toMatchObject({ streaming: true })
  })
})
