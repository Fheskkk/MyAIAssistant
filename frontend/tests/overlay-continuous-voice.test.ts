/**
 * 形象窗口连续语音保活与纯沉默门控回归测试：
 * 保护「用户不点结束就不挂断、沉默不调识别 API、软故障只提示并继续听、
 * 隐藏只闭麦保活、客户端退出/主动结束丢弃半截音频」的使用行为。
 */
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { captureControl, downlinkInstances, playingState } = vi.hoisted(() => ({
  captureControl: { onFrame: null as null | ((pcm: Int16Array) => void) },
  downlinkInstances: [] as Array<{ handlers: Record<string, (...args: never[]) => void> }>,
  playingState: { value: false },
}))

vi.mock('../src/composables/useAudioCapture', () => ({
  useAudioCapture: (options: { onFrame: (pcm: Int16Array) => void }) => ({
    sampleRate: { value: 16000 },
    start: async () => { captureControl.onFrame = options.onFrame },
    stop: async () => { captureControl.onFrame = null },
  }),
}))

vi.mock('../src/ws/stream', () => ({
  StreamConnection: class {
    handlers: Record<string, (...args: never[]) => void>
    constructor(handlers: Record<string, (...args: never[]) => void>) {
      this.handlers = handlers
      downlinkInstances.push(this)
    }
    connect(): void {}
    dispose(): void {}
  },
}))

vi.mock('../src/stores/voice', () => ({
  attachQueueEnvelope: () => {},
  clearAudioQueue: () => {},
  enqueuePcm: () => {},
  isPlaying: () => playingState.value,
  markSpeechDone: () => {},
  onPlaybackIdle: () => () => {},
}))

vi.mock('../src/stores/companion', () => ({
  clearCompanionAiExpressions: () => {},
  notifyCompanionAvatarAction: () => {},
  notifyCompanionEmotion: () => {},
  setCompanionEmotion: () => {},
  setCompanionState: () => {},
}))

vi.mock('../src/overlay/conversation-bridge', () => ({
  notifyOverlayConversationChanged: () => {},
}))

import { useOverlayConversation } from '../src/composables/useOverlayConversation'
import { setApiBase } from '../src/api/client'
import { __clearProfileResetHandlersForTests } from '../src/stores/profileActivity'

class FakeWS {
  static instances: FakeWS[] = []
  static readonly OPEN = 1
  readyState = 0
  binaryType = 'arraybuffer'
  listeners = new Map<string, Array<(ev: unknown) => void>>()
  sentText: string[] = []
  sentBinaryCount = 0

  constructor(public url: string) {
    FakeWS.instances.push(this)
  }

  addEventListener(type: string, fn: (ev: unknown) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn])
  }

  removeEventListener(type: string, fn: (ev: unknown) => void): void {
    this.listeners.set(type, (this.listeners.get(type) ?? []).filter((f) => f !== fn))
  }

  emit(type: string, ev: unknown = {}): void {
    for (const fn of [...(this.listeners.get(type) ?? [])]) fn(ev)
  }

  open(): void {
    this.readyState = FakeWS.OPEN
    this.emit('open')
  }

  closeFromServer(code: number, reason = ''): void {
    this.readyState = 3
    this.emit('close', { code, reason })
  }

  receiveFromServer(payload: unknown): void {
    this.emit('message', { data: JSON.stringify(payload) })
  }

  send(data: unknown): void {
    if (typeof data === 'string') this.sentText.push(data)
    else this.sentBinaryCount += 1
  }

  close(): void {
    this.readyState = 3
  }
}

async function settle(rounds = 20): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve()
    await nextTick()
  }
}

const LOUD = new Int16Array(1600).fill(12000)
const QUIET = new Int16Array(1600)

function pushQuiet(count: number): void {
  for (let i = 0; i < count; i += 1) captureControl.onFrame?.(QUIET)
}

function pushLoud(count: number): void {
  for (let i = 0; i < count; i += 1) captureControl.onFrame?.(LOUD)
}

let hiddenValue = false

beforeEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase('http://assistant.test')
  FakeWS.instances = []
  downlinkInstances.length = 0
  captureControl.onFrame = null
  playingState.value = false
  hiddenValue = false
  vi.stubGlobal('WebSocket', FakeWS)
  vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hiddenValue)
  vi.stubGlobal('fetch', vi.fn(async (input: unknown) => {
    const url = String(input)
    if (url.includes('config/speech/roles')) {
      return new Response(JSON.stringify({ roles: { asr: 'deepseek/asr' } }), { status: 200 })
    }
    if (url.includes('config/speech/providers')) {
      return new Response(JSON.stringify({ providers: [{ name: 'deepseek', api_key_set: true }] }), { status: 200 })
    }
    return new Response(JSON.stringify({
      params: { asr: { vad_threshold_db: -35, vad_silence_ms: 1000, vad_min_speech_ms: 200 } },
    }), { status: 200 })
  }))
})

afterEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase(undefined)
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('连续语音保活与纯沉默门控', () => {
  it('长时间纯沉默不建上行、不发音频、不触发识别；开口后连预滚音频一起建上行', async () => {
    vi.useFakeTimers()
    try {
      const overlay = useOverlayConversation()
      const startP = overlay.start()
      await vi.advanceTimersByTimeAsync(100)
      await startP
      expect(overlay.state.value).toBe('listening')

      // 持续 5 分钟（远超 60s 上限）纯静音帧
      pushQuiet(600)
      await vi.advanceTimersByTimeAsync(5 * 60 * 1000)
      await settle()
      expect(FakeWS.instances.length, '纯沉默再久也不应建立识别上行').toBe(0)
      expect(overlay.state.value, '沉默再久也保持连续对话不挂断').toBe('listening')

      // 先送几帧静音作为预滚，再开口 → 建立上行后应把预滚一并发出
      pushQuiet(5)
      pushLoud(4)
      expect(FakeWS.instances.length).toBe(1)
      const ws = FakeWS.instances[0]
      ws.open()
      await vi.advanceTimersByTimeAsync(10)
      await settle()
      expect(ws.sentBinaryCount, '开口后应补发预滚和已录语音帧').toBeGreaterThanOrEqual(4)
      overlay.dispose()
    } finally {
      vi.useRealTimers()
    }
  })

  it('识别超时/网络等软故障只提示原因并回到聆听，不挂断、不重发旧音频', async () => {
    for (const failCode of ['asr_timeout', 'asr_failed', 'asr_unreachable', 'asr_quota_or_rate']) {
      FakeWS.instances = []
      const overlay = useOverlayConversation()
      const startP = overlay.start()
      await vi.waitFor(() => expect(captureControl.onFrame).not.toBeNull())
      pushLoud(4)
      const first = FakeWS.instances[0]
      first.open()
      await startP
      await settle()

      pushQuiet(14)
      await vi.waitFor(() => expect(first.sentText.some((t) => t.includes('"end"'))).toBe(true))
      first.receiveFromServer({ type: 'speech_notice', kind: 'asr', code: failCode, message: `识别异常 ${failCode}` })
      first.closeFromServer(1000, failCode)
      await settle(30)

      expect(overlay.state.value, `${failCode} 不应结束连续会话`).toBe('listening')
      expect(overlay.notice.value).toContain(`识别异常 ${failCode}`)

      // 用户继续说话可以正常开启新一轮上行
      pushLoud(4)
      await vi.waitFor(() => expect(FakeWS.instances.length).toBeGreaterThan(1))
      const nextWs = FakeWS.instances[FakeWS.instances.length - 1]
      overlay.dispose()
      expect(nextWs.sentText.some((t) => t.includes('"end"'))).toBe(false)
    }
  })

  it('窗口隐藏时取消当前未收尾段（发 cancel 而非 end）并闭麦保活，恢复可见自动继续收音', async () => {
    const overlay = useOverlayConversation()
    const startP = overlay.start()
    await vi.waitFor(() => expect(captureControl.onFrame).not.toBeNull())
    pushLoud(4)
    const first = FakeWS.instances[0]
    first.open()
    await startP
    await settle()

    hiddenValue = true
    document.dispatchEvent(new Event('visibilitychange'))
    await settle(20)

    expect(first.sentText.some((t) => t.includes('"cancel"')), '隐藏应发 cancel 丢弃半句').toBe(true)
    expect(first.sentText.some((t) => t.includes('"end"')), '隐藏不得提交半句').toBe(false)
    expect(overlay.state.value, '隐藏闭麦不应结束连续会话状态').toBe('listening')

    // 隐藏期间即使完全没有麦克风回调，也不会产生新上行
    const countHidden = FakeWS.instances.length
    hiddenValue = false
    document.dispatchEvent(new Event('visibilitychange'))
    await settle(30)
    expect(overlay.state.value).toBe('listening')

    pushLoud(4)
    await vi.waitFor(() => expect(FakeWS.instances.length).toBeGreaterThan(countHidden))
    expect(overlay.state.value).toBe('listening')
    overlay.dispose()
  })

  it('用户主动结束或客户端退出（pagehide）时发 cancel 丢弃半句，不发 end 触发 AI', async () => {
    const overlay = useOverlayConversation()
    const startP = overlay.start()
    await vi.waitFor(() => expect(captureControl.onFrame).not.toBeNull())
    pushLoud(4)
    const first = FakeWS.instances[0]
    first.open()
    await startP
    await settle()

    window.dispatchEvent(new Event('pagehide'))
    await settle(20)

    expect(first.sentText.some((t) => t.includes('"cancel"')), '客户端退出必须发 cancel').toBe(true)
    expect(first.sentText.some((t) => t.includes('"end"')), '客户端退出不得发 end').toBe(false)
    expect(overlay.state.value).toBe('idle')

    // 退出后即使再有声音输入或服务端迟到帧也不会重开上行
    pushLoud(6)
    await settle(20)
    expect(FakeWS.instances.length).toBe(1)
  })
})
