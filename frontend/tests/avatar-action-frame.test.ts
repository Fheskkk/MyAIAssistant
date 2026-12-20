/**
 * avatar_action 帧（服务端下发的形象表情/动作指令）电脑端验收：
 * 1. 四种 action 合法帧解析为结构化事件，不触发 done（非收尾元数据帧）；
 * 2. 未知 action、非 clear_expressions 缺 capability_id、字段类型畸形 →
 *    忽略整帧零产物，且不断流（不误判为 done）；
 * 3. 帧内只有 capability_id：不下发文件路径，解析产物不做路径解释；
 * 4. StreamConnection 收到帧 → onAvatarAction 回调，onDone 不触发。
 *
 * 只用全局 WebSocket 替身与合成帧；不联网、不读真实连接档案。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { setApiBase } from '../src/api/client'
import { closeAllStreams, parseStreamFrame, StreamConnection } from '../src/ws/stream'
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
  const connection = new StreamConnection('ses_1', {
    onDelta: () => undefined,
    onDone: done,
    ...handlers,
  })
  connection.connect()
  const socket = FakeSocket.instances[FakeSocket.instances.length - 1]
  socket.emit('open')
  return { connection, socket, done }
}

function emitFrame(socket: FakeSocket, frame: unknown): void {
  socket.emit('message', { data: typeof frame === 'string' ? frame : JSON.stringify(frame) })
}

function baseFrame(overrides: Record<string, unknown> = {}) {
  return {
    type: 'avatar_action',
    session_id: 'ses_1',
    request_id: 'ava_9f2c',
    avatar_id: 'hiyori',
    action: 'motion',
    capability_id: 'motion:Idle:2',
    fade_ms: 300,
    ...overrides,
  }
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

describe('avatar_action 帧解析', () => {
  it.each([
    ['expression_on', 'expression:vts:tooth'],
    ['expression_off', 'expression:vts:tooth'],
    ['clear_expressions', undefined],
    ['motion', 'motion:Idle:2'],
  ])('合法 action %s → 结构化事件且不触发 done', (action, capabilityId) => {
    const frame = parseStreamFrame(JSON.stringify(baseFrame({
      action,
      capability_id: capabilityId,
    })))
    expect(frame.done).toBeUndefined()
    expect(frame.avatarAction).toEqual({
      sessionId: 'ses_1',
      requestId: 'ava_9f2c',
      avatarId: 'hiyori',
      action,
      capabilityId: capabilityId ?? '',
      fadeMs: 300,
    })
  })

  it('clear_expressions 可不带 capability_id（带了也只保留空串，不参与查表）', () => {
    const frame = parseStreamFrame(JSON.stringify(baseFrame({
      action: 'clear_expressions',
      capability_id: undefined,
    })))
    expect(frame.avatarAction?.capabilityId).toBe('')
    expect(frame.avatarAction?.action).toBe('clear_expressions')
  })

  it('fade_ms 缺省时事件不带该键（由客户端默认过渡兜底）', () => {
    const frame = parseStreamFrame(JSON.stringify(baseFrame({ fade_ms: undefined })))
    expect(frame.avatarAction).toBeDefined()
    expect(frame.avatarAction && 'fadeMs' in frame.avatarAction).toBe(false)
  })

  it('session_id 为 null（广播）时回落空串，帧仍被认领', () => {
    const frame = parseStreamFrame(JSON.stringify(baseFrame({ session_id: null })))
    expect(frame.avatarAction?.sessionId).toBe('')
  })

  it.each([
    ['未知 action', { action: 'expression_toggle' }],
    ['缺 action', { action: undefined }],
    ['expression_on 缺 capability_id', { action: 'expression_on', capability_id: undefined }],
    ['expression_on capability_id 空串', { action: 'expression_on', capability_id: '' }],
    ['expression_off 缺 capability_id', { action: 'expression_off', capability_id: undefined }],
    ['motion 缺 capability_id', { action: 'motion', capability_id: undefined }],
    ['缺 avatar_id', { avatar_id: undefined }],
    ['avatar_id 非串', { avatar_id: 7 }],
    ['capability_id 非串', { capability_id: 7 }],
    ['fade_ms 负值', { fade_ms: -1 }],
    ['fade_ms 非数', { fade_ms: '300ms' }],
    ['session_id 类型不符', { session_id: 1 }],
    ['request_id 类型不符', { request_id: {} }],
  ])('畸形帧（%s）忽略整帧零产物，不误判为 done', (_label, overrides) => {
    expect(parseStreamFrame(JSON.stringify(baseFrame(overrides)))).toEqual({})
  })

  it('非 JSON / 非对象 / 缺 type 一律零产物', () => {
    expect(parseStreamFrame('{not json')).toEqual({})
    expect(parseStreamFrame('"avatar_action"')).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ avatar_id: 'hiyori', action: 'motion' }))).toEqual({})
  })
})

describe('avatar_action 帧分发', () => {
  it('合法帧 → onAvatarAction 回调，且不触发 done', () => {
    const onAvatarAction = vi.fn()
    const { socket, done } = openStream({ onAvatarAction })
    emitFrame(socket, baseFrame({ action: 'expression_on', capability_id: 'expression:vts:tooth' }))

    expect(onAvatarAction).toHaveBeenCalledTimes(1)
    expect(onAvatarAction.mock.calls[0][0]).toMatchObject({
      avatarId: 'hiyori',
      action: 'expression_on',
      capabilityId: 'expression:vts:tooth',
    })
    expect(done).not.toHaveBeenCalled()
  })

  it('畸形帧零回调零 done（不断流）', () => {
    const onAvatarAction = vi.fn()
    const { socket, done } = openStream({ onAvatarAction })
    emitFrame(socket, baseFrame({ action: 'shake' }))
    emitFrame(socket, 'not-json')

    expect(onAvatarAction).not.toHaveBeenCalled()
    expect(done).not.toHaveBeenCalled()
  })

  it('未挂 onAvatarAction 时收帧零影响（旧调用面兼容）', () => {
    const { socket, done } = openStream()
    expect(() => emitFrame(socket, baseFrame())).not.toThrow()
    expect(done).not.toHaveBeenCalled()
  })
})
