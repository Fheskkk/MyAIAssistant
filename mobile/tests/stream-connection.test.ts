import { describe, expect, it } from 'vitest'

import { StreamConnection } from '../src/ws/stream'
import type { StreamStatus } from '../src/ws/stream'

type Listener = (event: Record<string, unknown>) => void

class FakeSocket {
  readyState = 0
  private listeners = new Map<string, Listener[]>()
  closedCode: number | null = null

  addEventListener(type: string, listener: Listener): void {
    const list = this.listeners.get(type) ?? []
    list.push(listener)
    this.listeners.set(type, list)
  }

  emit(type: string, event: Record<string, unknown>): void {
    for (const listener of this.listeners.get(type) ?? []) listener(event)
  }

  open(): void {
    this.readyState = 1
    this.emit('open', {})
  }

  message(data: string | ArrayBuffer): void {
    this.emit('message', { data })
  }

  close(code = 1000): void {
    this.closedCode = code
    this.readyState = 3
    this.emit('close', { code })
  }
}

function makeTimers() {
  let seq = 0
  const pending = new Map<number, () => void>()
  return {
    setTimer: (fn: () => void) => {
      seq += 1
      pending.set(seq, fn)
      return seq as unknown as ReturnType<typeof setTimeout>
    },
    clearTimer: (handle: ReturnType<typeof setTimeout>) => {
      pending.delete(handle as unknown as number)
    },
    fire(handle: ReturnType<typeof setTimeout>) {
      const fn = pending.get(handle as unknown as number)
      pending.delete(handle as unknown as number)
      fn?.()
    },
    fireAll() {
      for (const [handle, fn] of [...pending.entries()]) {
        pending.delete(handle)
        fn()
      }
    },
    size() {
      return pending.size
    },
  }
}

function setup() {
  const sockets: FakeSocket[] = []
  const timers = makeTimers()
  const statuses: StreamStatus[] = []
  const deltas: string[] = []
  let authFailed = false
  let dones = 0
  let lastTimerHandle: ReturnType<typeof setTimeout> | null = null
  const connection = new StreamConnection(
    'ws://127.0.0.1:8800/stream/ses_1?token=t',
    {
      onDelta: (delta) => deltas.push(delta),
      onDone: () => {
        dones += 1
      },
      onStatus: (status) => statuses.push(status),
      onAuthFailed: () => {
        authFailed = true
      },
    },
    {
      wsFactory: () => {
        const socket = new FakeSocket()
        sockets.push(socket)
        return socket as unknown as WebSocket
      },
      setTimer: (fn) => {
        const handle = timers.setTimer(fn)
        lastTimerHandle = handle
        return handle
      },
      clearTimer: timers.clearTimer,
      random: () => 0,
    },
  )
  return {
    connection,
    sockets,
    timers,
    statuses,
    deltas,
    isAuthFailed: () => authFailed,
    doneCount: () => dones,
    lastTimer: () => lastTimerHandle,
  }
}

describe('StreamConnection', () => {
  it('open 后逐帧派发 delta/done', () => {
    const ctx = setup()
    ctx.connection.connect()
    ctx.sockets[0].open()
    ctx.sockets[0].message(JSON.stringify({ type: 'chunk', session_id: 'ses_1', delta: '你' }))
    ctx.sockets[0].message(JSON.stringify({ type: 'chunk', session_id: 'ses_1', delta: '好' }))
    ctx.sockets[0].message(JSON.stringify({ type: 'done' }))

    expect(ctx.deltas).toEqual(['你', '好'])
    expect(ctx.doneCount()).toBe(1)
    expect(ctx.statuses).toContain('open')
  })

  it('audio_chunk 后的二进制 PCM 与最近 header 配对投递', () => {
    const sockets: FakeSocket[] = []
    const chunks: unknown[] = []
    const binaries: ArrayBuffer[] = []
    const connection = new StreamConnection('ws://example.test/stream/s1', {
      onAudioChunk: (header) => chunks.push(header),
      onAudioBinary: (_header, bytes) => binaries.push(bytes),
    }, {
      wsFactory: () => {
        const socket = new FakeSocket()
        sockets.push(socket)
        return socket as unknown as WebSocket
      },
    })
    connection.connect()
    sockets[0].open()
    sockets[0].message(JSON.stringify({
      type: 'audio_chunk', speech_id: 'sp_1', seq: 0, sample_rate: 16000,
    }))
    const pcm = new Uint8Array([1, 2, 3, 4]).buffer
    sockets[0].message(pcm)

    expect(chunks).toHaveLength(1)
    expect(binaries).toEqual([pcm])
  })

  it('断线后指数退避重连，重连成功后恢复 open', () => {
    const ctx = setup()
    ctx.connection.connect()
    const first = ctx.sockets[0]
    first.open()
    first.close(1006)
    expect(ctx.statuses[ctx.statuses.length - 1]).toBe('reconnecting')
    expect(ctx.timers.size()).toBe(1)
    ctx.timers.fireAll()
    expect(ctx.sockets).toHaveLength(2)
    ctx.sockets[1].open()
    expect(ctx.statuses[ctx.statuses.length - 1]).toBe('open')
  })

  it('confirm_result 只派发一次，畸形与未知帧不断流', () => {
    const sockets: FakeSocket[] = []
    const results: unknown[] = []
    const deltas: string[] = []
    let dones = 0
    const connection = new StreamConnection('ws://example.test/stream/s1', {
      onConfirmResult: (event) => results.push(event),
      onDelta: (delta) => deltas.push(delta),
      onDone: () => {
        dones += 1
      },
    }, {
      wsFactory: () => {
        const socket = new FakeSocket()
        sockets.push(socket)
        return socket as unknown as WebSocket
      },
    })
    connection.connect()
    sockets[0].open()

    sockets[0].message(JSON.stringify({
      type: 'confirm_result', proposal_id: 'prop_1', status: 'executed', message: '已确认并执行。',
    }))
    // 未知 status / 未知 type / 非 JSON：忽略该帧，连接与后续帧照常
    sockets[0].message(JSON.stringify({ type: 'confirm_result', proposal_id: 'prop_1', status: 'applied' }))
    sockets[0].message(JSON.stringify({ type: 'future_frame', foo: 1 }))
    sockets[0].message('{"broken"')
    sockets[0].message(JSON.stringify({ type: 'chunk', session_id: 'ses_1', delta: '你' }))
    sockets[0].message(JSON.stringify({ type: 'done' }))

    expect(results).toEqual([
      { id: 'prop_1', proposalId: 'prop_1', status: 'executed', message: '已确认并执行。' },
    ])
    expect(deltas).toEqual(['你'])
    expect(dones).toBe(1)
    expect(connection.status).toBe('open')
  })

  it('1003/1008/1009 关闭：给出中文原因且不再自动重连', () => {
    for (const code of [1003, 1008, 1009]) {
      const ctx = setup()
      const closed: Array<{ code: number; message: string; willRetry: boolean }> = []
      const connection = new StreamConnection('ws://example.test/stream/s1', {
        onClosed: (info) => closed.push(info),
      }, {
        wsFactory: () => {
          const socket = new FakeSocket()
          ctx.sockets.push(socket)
          return socket as unknown as WebSocket
        },
        setTimer: ctx.timers.setTimer,
        clearTimer: ctx.timers.clearTimer,
        random: () => 0,
      })
      connection.connect()
      ctx.sockets[0].open()
      ctx.sockets[0].close(code)

      expect(closed).toHaveLength(1)
      expect(closed[0]).toMatchObject({ code, willRetry: false })
      expect(closed[0].message).toContain(String(code))
      expect(ctx.timers.size()).toBe(0)
      expect(connection.status).toBe('closed')
    }
  })

  it('1013 暂不可用：提示原因但照常退避重连', () => {
    const ctx = setup()
    const closed: Array<{ message: string; willRetry: boolean }> = []
    const connection = new StreamConnection('ws://example.test/stream/s1', {
      onClosed: (info) => closed.push(info),
    }, {
      wsFactory: () => {
        const socket = new FakeSocket()
        ctx.sockets.push(socket)
        return socket as unknown as WebSocket
      },
      setTimer: ctx.timers.setTimer,
      clearTimer: ctx.timers.clearTimer,
      random: () => 0,
    })
    connection.connect()
    ctx.sockets[0].open()
    ctx.sockets[0].close(1013)

    expect(closed).toEqual([
      { code: 1013, message: expect.stringContaining('1013'), willRetry: true },
    ])
    expect(ctx.timers.size()).toBe(1)
    expect(connection.status).toBe('reconnecting')
  })

  it('4401 认证失败不重连并回调 onAuthFailed', () => {
    const ctx = setup()
    ctx.connection.connect()
    const first = ctx.sockets[0]
    first.open()
    first.close(4401)

    expect(ctx.isAuthFailed()).toBe(true)
    expect(ctx.timers.size()).toBe(0)
    expect(ctx.connection.status).toBe('closed')
  })

  it('连接看门狗：10s 未 open 强制关闭触发重连', () => {
    const ctx = setup()
    ctx.connection.connect()
    const first = ctx.sockets[0]
    expect(ctx.timers.size()).toBe(1)
    // 看门狗定时器直接触发
    const watchdog = ctx.lastTimer()
    expect(watchdog).not.toBeNull()
    ctx.timers.fire(watchdog as ReturnType<typeof setTimeout>)
    expect(first.closedCode).toBe(1000) // 看门狗 close() 走默认码 → close 事件
    // close() 触发 close 事件 → 进入重连
    expect(ctx.statuses[ctx.statuses.length - 1]).toBe('reconnecting')
  })

  it('dispose 后不再重连且状态 closed', () => {
    const ctx = setup()
    ctx.connection.connect()
    ctx.sockets[0].open()
    ctx.connection.dispose()
    expect(ctx.connection.status).toBe('closed')
    expect(ctx.timers.size()).toBe(0)
  })
})
