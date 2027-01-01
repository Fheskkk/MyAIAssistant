/**
 * WS 实时消息契约（ws-protocol.md §2.5 / §8 / §9.1）电脑端验收：
 * 1. `confirm_result` 合法帧解析为终态事件（五种契约状态 + message 兜底），不触发 done；
 * 2. `tool_call` 不是契约帧：解析零产物、分发零回调，也不结束本轮；
 * 3. 未知/畸形帧（非 JSON、非对象、未知 type、字段类型不符、非法 status）忽略且不断流；
 * 4. 关闭码：4401 置认证失败且不再重连；1013 等异常码给出说明后照常退避重连。
 *
 * 只用全局 WebSocket 替身与合成帧；不联网、不读真实连接档案。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { setApiBase } from '../src/api/client'
import {
  closeAllStreams,
  describeStreamClose,
  parseStreamFrame,
  StreamConnection,
} from '../src/ws/stream'
import type { StreamHandlers } from '../src/ws/stream'

type Listener = (event: unknown) => void

class FakeSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static instances: FakeSocket[] = []

  readyState = FakeSocket.OPEN
  binaryType = 'blob'
  url: string
  sent: string[] = []
  close = vi.fn((code?: number) => {
    void code
    this.readyState = FakeSocket.CLOSED
  })
  private listeners = new Map<string, Listener[]>()

  constructor(url: string) {
    this.url = url
    FakeSocket.instances.push(this)
  }

  send(data: string): void {
    this.sent.push(data)
  }

  addEventListener(type: string, listener: Listener): void {
    const bucket = this.listeners.get(type) ?? []
    bucket.push(listener)
    this.listeners.set(type, bucket)
  }

  removeEventListener(): void {}

  emit(type: string, event: unknown = {}): void {
    for (const listener of [...(this.listeners.get(type) ?? [])]) listener(event)
  }
}

function openStream(handlers: Partial<StreamHandlers> = {}) {
  const done = vi.fn()
  const deltas: string[] = []
  const connection = new StreamConnection({
    onDelta: (delta: string) => deltas.push(delta),
    onDone: done,
    ...handlers,
  })
  connection.connect()
  const socket = FakeSocket.instances[FakeSocket.instances.length - 1]
  socket.emit('open')
  return { connection, socket, done, deltas }
}

function emitFrame(socket: FakeSocket, frame: unknown): void {
  socket.emit('message', { data: typeof frame === 'string' ? frame : JSON.stringify(frame) })
}

beforeEach(() => {
  FakeSocket.instances = []
  vi.stubGlobal('WebSocket', FakeSocket)
  setApiBase('http://assistant.test')
})

afterEach(() => {
  closeAllStreams()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  setApiBase(null)
  localStorage.clear()
})

describe('confirm_result 帧解析', () => {
  it.each([
    ['executed', '已确认并执行。'],
    ['rejected', '已拒绝，未执行任何改动。'],
    ['expired', '确认已超时，未执行任何改动。'],
    ['failed', '已确认但执行失败。'],
    ['unknown', '没有找到这次确认的有效记录，未执行任何改动。'],
  ])('合法终态 %s → 事件 + proposalId 透传，且不触发 done', (status, message) => {
    const frame = parseStreamFrame(JSON.stringify({
      type: 'confirm_result',
      session_id: 'ses_1',
      id: 'prop_1',
      proposal_id: 'prop_1',
      status,
      message,
    }))
    expect(frame.done).toBeUndefined()
    expect(frame.confirmResult).toEqual({
      proposalId: 'prop_1',
      id: 'prop_1',
      status,
      message,
    })
  })

  it('proposal_id 缺省回退 id；message 缺失时留空由界面兜底', () => {
    const frame = parseStreamFrame(JSON.stringify({
      type: 'confirm_result', id: 'prop_2', status: 'executed',
    }))
    expect(frame.confirmResult).toEqual({
      proposalId: 'prop_2', id: 'prop_2', status: 'executed', message: '',
    })
  })

  it.each([
    ['缺 status', { type: 'confirm_result', proposal_id: 'prop_1', id: 'prop_1' }],
    ['非法 status', { type: 'confirm_result', proposal_id: 'prop_1', id: 'prop_1', status: 'pending' }],
    ['契约外别名 confirmed', { type: 'confirm_result', proposal_id: 'prop_1', id: 'prop_1', status: 'confirmed' }],
    ['status 类型不符', { type: 'confirm_result', proposal_id: 'prop_1', status: 1 }],
    ['缺提案 id', { type: 'confirm_result', status: 'executed' }],
  ])('畸形帧（%s）忽略整帧，不误判为 done', (_label, frame) => {
    expect(parseStreamFrame(JSON.stringify(frame))).toEqual({})
  })
})

describe('tool_call 不再被消费', () => {
  it('解析返回零产物', () => {
    const frame = parseStreamFrame(JSON.stringify({
      type: 'tool_call', id: 'call_1', name: 'search', args: { q: 'x' }, status: 'running',
    }))
    expect(frame).toEqual({})
    expect(frame.done).toBeUndefined()
  })

  it('连接层忽略该帧，后续 chunk/done 照常投递', () => {
    const { socket, done, deltas } = openStream()
    emitFrame(socket, { type: 'tool_call', id: 'call_1', name: 'search', args: {} })
    emitFrame(socket, { type: 'chunk', session_id: 'ses_1', delta: '你好' })
    emitFrame(socket, { type: 'done' })
    expect(deltas).toEqual(['你好'])
    expect(done).toHaveBeenCalledTimes(1)
  })
})

describe('连接层分发与容错', () => {
  it('confirm_result 只回调一次，且不触发 done', () => {
    const onConfirmResult = vi.fn()
    const { socket, done } = openStream({ onConfirmResult })
    emitFrame(socket, {
      type: 'confirm_result', session_id: 'ses_1', id: 'prop_9', proposal_id: 'prop_9',
      status: 'rejected', message: '已拒绝，未执行任何改动。',
    })
    expect(onConfirmResult).toHaveBeenCalledTimes(1)
    expect(onConfirmResult).toHaveBeenCalledWith({
      proposalId: 'prop_9', id: 'prop_9', status: 'rejected',
      message: '已拒绝，未执行任何改动。',
    })
    expect(done).not.toHaveBeenCalled()
  })

  it('未知 type / 非 JSON / 非对象 / 畸形 confirm_result 忽略后连接不断流', () => {
    const onConfirmResult = vi.fn()
    const { socket, done, deltas } = openStream({ onConfirmResult })
    emitFrame(socket, { type: 'future_frame', payload: { x: 1 } })
    emitFrame(socket, 'not-json-at-all')
    emitFrame(socket, '[1,2,3]')
    emitFrame(socket, { type: 'confirm_result', proposal_id: 'prop_1', status: 'what' })
    emitFrame(socket, { type: 'confirm_result', proposal_id: 'prop_1' })
    emitFrame(socket, { type: 'chunk', session_id: 'ses_1', delta: '还在' })
    emitFrame(socket, { type: 'done' })

    expect(onConfirmResult).not.toHaveBeenCalled()
    expect(deltas).toEqual(['还在'])
    expect(done).toHaveBeenCalledTimes(1)
  })
})

describe('intention_notice 帧（安排变更通知卡片）', () => {
  it('解析为结构化事件：action / intention_id / title / horizon 与可选字段', () => {
    const created = parseStreamFrame(JSON.stringify({
      type: 'intention_notice', session_id: 'timeline', action: 'created',
      intention_id: 'int_1', title: '买牛奶', horizon: 'today',
      due_at: '2026-12-28T18:00:00+08:00', recur: 'daily',
      event_id: 'evt_1', ts: '2026-12-28T10:00:00+08:00',
    }))
    expect(created.done).toBeUndefined()
    expect(created.intentionNotice).toEqual({
      action: 'created', intentionId: 'int_1', title: '买牛奶', horizon: 'today',
      dueAt: '2026-12-28T18:00:00+08:00', recur: 'daily',
      eventId: 'evt_1', ts: '2026-12-28T10:00:00+08:00',
    })

    const cancelled = parseStreamFrame(JSON.stringify({
      type: 'intention_notice', session_id: 'timeline', action: 'cancelled',
      intention_id: 'int_2', title: '医保方案', horizon: 'month', reason: '不需要了',
    }))
    expect(cancelled.intentionNotice).toEqual({
      action: 'cancelled', intentionId: 'int_2', title: '医保方案', horizon: 'month',
      reason: '不需要了',
    })
  })

  it.each([
    ['未知 action', { type: 'intention_notice', action: 'updated', intention_id: 'int_1', title: 'x', horizon: 'today' }],
    ['缺 intention_id', { type: 'intention_notice', action: 'created', title: 'x', horizon: 'today' }],
    ['缺 horizon', { type: 'intention_notice', action: 'created', intention_id: 'int_1', title: 'x' }],
    ['字段类型不符', { type: 'intention_notice', action: 'created', intention_id: 1, title: 'x', horizon: 'today' }],
  ])('畸形帧（%s）忽略整帧，不误判为 done', (_label, frame) => {
    expect(parseStreamFrame(JSON.stringify(frame))).toEqual({})
  })

  it('连接层只回调一次，且不触发 done', () => {
    const onIntentionNotice = vi.fn()
    const { socket, done } = openStream({ onIntentionNotice })
    emitFrame(socket, {
      type: 'intention_notice', session_id: 'timeline', action: 'created',
      intention_id: 'int_1', title: '买牛奶', horizon: 'today',
    })
    expect(onIntentionNotice).toHaveBeenCalledTimes(1)
    expect(onIntentionNotice).toHaveBeenCalledWith({
      action: 'created', intentionId: 'int_1', title: '买牛奶', horizon: 'today',
    })
    expect(done).not.toHaveBeenCalled()
  })
})

describe('关闭码处理', () => {
  it('关闭码有可读说明（契约 §6）', () => {
    expect(describeStreamClose(1000)).toContain('正常')
    expect(describeStreamClose(1003)).toContain('1003')
    expect(describeStreamClose(1013)).toContain('1013')
    expect(describeStreamClose(4401)).toContain('4401')
    expect(describeStreamClose(9876)).toContain('9876')
  })

  it('4401 = 认证失败：不再重连', () => {
    vi.useFakeTimers()
    const { socket } = openStream()
    socket.emit('close', { code: 4401, reason: 'unauthorized' })
    vi.advanceTimersByTime(6000)
    expect(FakeSocket.instances).toHaveLength(1)
  })

  it('1013 等服务端异常码：说明后照常退避重连', () => {
    vi.useFakeTimers()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const { socket } = openStream()
    socket.emit('close', { code: 1013, reason: 'unavailable' })
    vi.advanceTimersByTime(600)
    expect(FakeSocket.instances).toHaveLength(2)
    expect(warn.mock.calls.some((call) => String(call[0]).includes('1013'))).toBe(true)
  })
})
