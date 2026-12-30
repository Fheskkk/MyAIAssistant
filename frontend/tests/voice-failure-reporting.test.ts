/**
 * 语音失败原因准确提示回归测试：
 * 保护用户不再只看到「语音启动失败，请再点一次试试」，而是看到具体可处理的原因；
 * 同时保护开启新策略时不产生假「(语音)」消息、不卡在思考态，旧解析行为不受新帧影响。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { captureControl } = vi.hoisted(() => ({
  captureControl: {
    onFrame: null as null | ((pcm: Int16Array) => void),
    startImpl: null as null | (() => Promise<void>),
  },
}))

vi.mock('../src/composables/useAudioCapture', () => ({
  useAudioCapture: (options: { onFrame: (pcm: Int16Array) => void }) => ({
    sampleRate: { value: 16000 },
    start: async () => {
      captureControl.onFrame = options.onFrame
      if (captureControl.startImpl) await captureControl.startImpl()
    },
    stop: async () => {
      captureControl.onFrame = null
    },
  }),
}))

import { parseStreamFrame } from '../src/ws/stream'
import { useVoiceSession } from '../src/composables/useVoiceSession'
import { useVoiceInput } from '../src/composables/useVoiceInput'
import { classifyMicFailure } from '../src/audio/voiceErrors'
import { setApiBase } from '../src/api/client'
import { __clearProfileResetHandlersForTests } from '../src/stores/profileActivity'

class ControllableWebSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static instances: ControllableWebSocket[] = []
  readonly url: string
  readyState = ControllableWebSocket.CONNECTING
  binaryType = 'arraybuffer'
  listeners = new Map<string, Array<(ev: unknown) => void>>()
  sent: unknown[] = []
  closeCalls: Array<{ code?: number; reason?: string }> = []

  constructor(url: string) {
    this.url = url
    ControllableWebSocket.instances.push(this)
  }

  addEventListener(type: string, fn: (ev: unknown) => void): void {
    const list = this.listeners.get(type) ?? []
    list.push(fn)
    this.listeners.set(type, list)
  }

  removeEventListener(type: string, fn: (ev: unknown) => void): void {
    this.listeners.set(type, (this.listeners.get(type) ?? []).filter((item) => item !== fn))
  }

  emit(type: string, ev: unknown = {}): void {
    for (const fn of [...(this.listeners.get(type) ?? [])]) fn(ev)
  }

  serverOpen(): void {
    this.readyState = ControllableWebSocket.OPEN
    this.emit('open')
  }

  serverClose(code: number, reason = ''): void {
    this.readyState = ControllableWebSocket.CLOSED
    this.emit('close', { code, reason })
  }

  serverMessage(payload: unknown): void {
    this.emit('message', { data: typeof payload === 'string' ? payload : JSON.stringify(payload) })
  }

  send(data: unknown): void {
    this.sent.push(data)
  }

  close(code?: number, reason?: string): void {
    this.closeCalls.push({ code, reason })
    this.readyState = ControllableWebSocket.CLOSED
  }
}

async function flushMicrotasks(count = 8): Promise<void> {
  for (let i = 0; i < count; i += 1) await Promise.resolve()
}

beforeEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase('http://assistant.test')
  ControllableWebSocket.instances = []
  captureControl.onFrame = null
  captureControl.startImpl = null
  vi.stubGlobal('WebSocket', ControllableWebSocket)
})

afterEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase(undefined)
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('帧解析：新提示帧与旧兼容', () => {
  it('旧式未知帧与新提示帧都不触发 done，畸形提示帧整帧忽略', () => {
    const unknown = parseStreamFrame(JSON.stringify({ type: 'future_frame', foo: 1 }))
    expect(unknown, '未知 type 必须零产物、不误判收尾').toEqual({})

    const ok = parseStreamFrame(JSON.stringify({
      type: 'speech_notice', kind: 'tts', code: 'tts_timeout', message: '语音合成超时',
    }))
    expect(ok.done).toBeUndefined()
    expect(ok.speechNotice).toEqual({ kind: 'tts', code: 'tts_timeout', message: '语音合成超时' })

    for (const bad of [
      { type: 'speech_notice', kind: 'other', code: 'x', message: 'm' },
      { type: 'speech_notice', kind: 'tts', code: '', message: 'm' },
      { type: 'speech_notice', kind: 'tts', code: 'x', message: '' },
    ]) {
      expect(parseStreamFrame(JSON.stringify(bad)), '畸形 speech_notice 应整帧忽略且不触发收尾').toEqual({})
    }
  })
})

describe('useVoiceSession：关闭原因码翻译成具体中文原因', () => {
  it.each([
    ['asr_not_configured', 1013, '尚未配置语音识别模型'],
    ['asr_key_missing', 1013, 'API Key'],
    ['asr_config_invalid', 1013, '配置无效'],
    ['asset_store_missing', 1013, '无法保存语音'],
    ['uplink_busy', 1008, '另一处'],
  ])('服务端以 reason=%s 关闭时，onError 收到对应原因且不触发 onFinal', async (reasonCode, closeCode, expectedPart) => {
    const onError = vi.fn()
    const onFinal = vi.fn()
    const session = useVoiceSession({ onError, onFinal })

    const pending = session.start()
    const ws = ControllableWebSocket.instances[0]
    ws.serverOpen()
    await vi.waitFor(() => expect(session.state.value).toBe('recording'))
    ws.serverClose(closeCode, reasonCode)
    await pending

    expect(onFinal, '未成功识别绝不可触发 onFinal 让界面等 AI').not.toHaveBeenCalled()
    expect(onError).toHaveBeenCalledTimes(1)
    expect(onError.mock.calls[0][0].code).toBe(reasonCode)
    expect(onError.mock.calls[0][0].message, `提示里应包含「${expectedPart}」，实得 ${JSON.stringify(onError.mock.calls)}`)
      .toContain(expectedPart)
    session.dispose()
  })

  it('握手前被拒（浏览器只给 1006）时通过 HTTP 探活区分令牌失效与断网', async () => {
    const fetch401 = vi.fn(async () => new Response(JSON.stringify({ error: 'unauthorized' }), { status: 401 }))
    vi.stubGlobal('fetch', fetch401)
    const onAuth = vi.fn()
    const s1 = useVoiceSession({ onError: onAuth })
    const p1 = s1.start()
    ControllableWebSocket.instances[0].serverClose(1006, '')
    await p1
    expect(onAuth.mock.calls[0]?.[0]?.code, 'HTTP 401 时应提示访问令牌无效').toBe('unauthorized')
    s1.dispose()

    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('network down') }))
    const onNet = vi.fn()
    const s2 = useVoiceSession({ onError: onNet })
    const p2 = s2.start()
    ControllableWebSocket.instances[1].serverClose(1006, '')
    await p2
    expect(onNet.mock.calls[0]?.[0]?.code, 'HTTP 也连不上时应提示服务器不可达').toBe('server_unreachable')
    s2.dispose()

    // HTTP 正常但 WS 未打开 → 说明只是实时通道问题
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })))
    const onWs = vi.fn()
    const s3 = useVoiceSession({ onError: onWs })
    const p3 = s3.start()
    ControllableWebSocket.instances[2].serverClose(1006, '')
    await p3
    expect(onWs.mock.calls[0]?.[0]?.code).toBe('voice_ws_unreachable')
    s3.dispose()
  })

  it('麦克风采集阶段失败直接报真实原因（如未找到设备），不静默返回 false', async () => {
    captureControl.startImpl = async () => {
      const err = new Error('device missing') as Error & { name: string }
      err.name = 'NotFoundError'
      throw err
    }
    const onError = vi.fn()
    const session = useVoiceSession({ onError })
    const pending = session.start()
    ControllableWebSocket.instances[0].serverOpen()
    const ok = await pending

    expect(ok).toBe(false)
    expect(onError).toHaveBeenCalledTimes(1)
    expect(onError.mock.calls[0][0].code).toBe('mic_not_found')
    expect(onError.mock.calls[0][0].message).toContain('没有检测到可用的麦克风设备')
    session.dispose()
  })
})

describe('useVoiceSession：discard 模式收尾时序', () => {
  async function startRecordingDiscardSession() {
    const onError = vi.fn()
    const onFinal = vi.fn()
    const session = useVoiceSession({
      vad: 'off',
      discardOnAsrFailure: true,
      onError,
      onFinal,
    })
    const pending = session.start()
    const ws = ControllableWebSocket.instances[0]
    ws.serverOpen()
    await vi.waitFor(() => expect(session.state.value).toBe('recording'))
    await pending
    // 送入 10 帧 × 100ms = 1s 音频（超过最短 100ms 门槛）
    for (let i = 0; i < 10; i += 1) captureControl.onFrame?.(new Int16Array(1600).fill(1))
    return { session, ws, onError, onFinal }
  }

  it('手动停止后等服务端回话：识别 401 失败时只报一次原因、绝不进入思考等待', async () => {
    const { session, ws, onError, onFinal } = await startRecordingDiscardSession()
    expect(new URL(ws.url).searchParams.get('on_asr_failure')).toBe('discard')

    await session.stop('manual')
    expect(session.state.value, '发出 end 后应停在「识别中」等待服务端结论').toBe('transcribing')
    expect(onFinal, '服务端尚未确认识别成功，不能提前触发 onFinal').not.toHaveBeenCalled()
    expect(ws.closeCalls, '客户端不能先关连接导致收不到服务端原因').toEqual([])

    ws.serverMessage({ type: 'speech_notice', kind: 'asr', code: 'asr_auth_failed', message: '语音识别失败：API Key 无效或没有权限' })
    ws.serverClose(1000, 'asr_auth_failed')
    await flushMicrotasks()

    expect(onFinal, '已丢弃的识别不得触发 onFinal').not.toHaveBeenCalled()
    expect(onError, '上行消息 + 关闭 reason 两条信号只能合并回调一次').toHaveBeenCalledTimes(1)
    expect(onError.mock.calls[0][0]).toEqual({
      code: 'asr_auth_failed',
      message: '语音识别失败：API Key 无效或没有权限',
      phase: 'asr',
    })
    expect(session.state.value).toBe('idle')
    session.dispose()
  })

  it('discard 模式下识别成功：服务端正常关闭后才触发 onFinal', async () => {
    const { session, ws, onError, onFinal } = await startRecordingDiscardSession()
    await session.stop('manual')
    expect(session.state.value).toBe('transcribing')

    ws.serverClose(1000, '')
    await flushMicrotasks()
    expect(onFinal).toHaveBeenCalledTimes(1)
    expect(onError).not.toHaveBeenCalled()
    expect(session.state.value).toBe('idle')
    session.dispose()
  })

  it('discard 模式下服务端主动拒绝未装配（开局 1013）时不进入录音也不触发 onFinal', async () => {
    const onError = vi.fn()
    const onFinal = vi.fn()
    const session = useVoiceSession({ discardOnAsrFailure: true, onError, onFinal })
    const pending = session.start()
    const ws = ControllableWebSocket.instances[0]
    ws.serverOpen()
    await Promise.resolve()
    ws.serverClose(1013, 'asr_not_configured')
    const ok = await pending

    expect(ok).toBe(false)
    expect(onFinal).not.toHaveBeenCalled()
    expect(onError).toHaveBeenCalledTimes(1)
    expect(onError.mock.calls[0][0].code).toBe('asr_not_configured')
    session.dispose()
  })
})

describe('麦克风与 /audio 错误展示', () => {
  it('麦克风预探与分类区分权限被拒、未找到设备、被占用', () => {
    expect(classifyMicFailure({ name: 'NotAllowedError' }).code).toBe('mic_permission_denied')
    const missing = classifyMicFailure({ name: 'NotFoundError' })
    expect(missing.code).toBe('mic_not_found')
    expect(missing.message).not.toContain('权限被拒绝')
    expect(classifyMicFailure({ name: 'NotReadableError' }).code).toBe('mic_busy')
  })

  it('useVoiceInput 在 discard 模式下直接展示服务端返回的具体原因，不再写「录音未送达」', async () => {
    const track = { stop: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn() }
    const stream = { getTracks: () => [track], addEventListener: vi.fn(), removeEventListener: vi.fn() }
    vi.stubGlobal('navigator', {
      ...navigator,
      mediaDevices: { getUserMedia: vi.fn(async () => stream) },
    })
    class FakeAudioContext {
      static last: FakeAudioContext | null = null
      destination = {}
      proc: { onaudioprocess: ((e: unknown) => void) | null } = { onaudioprocess: null }
      constructor(_o?: unknown) { FakeAudioContext.last = this }
      createMediaStreamSource() { return { connect: vi.fn(), disconnect: vi.fn() } }
      createScriptProcessor() { return { ...this.proc, connect: vi.fn(), disconnect: vi.fn(), set onaudioprocess(fn: ((e: unknown) => void) | null) { FakeAudioContext.last!.proc.onaudioprocess = fn }, get onaudioprocess() { return FakeAudioContext.last!.proc.onaudioprocess } } }
      close() { return Promise.resolve() }
    }
    vi.stubGlobal('AudioContext', FakeAudioContext)
    const fetchMock = vi.fn(async () => new Response(
      JSON.stringify({ error: 'asr_auth_failed', detail: '语音识别失败：API Key 无效或没有权限' }),
      { status: 502 },
    ))
    vi.stubGlobal('fetch', fetchMock)
    const onTranscribed = vi.fn()
    const voice = useVoiceInput({ onTranscribed, onRefocus: vi.fn(), discardOnAsrFailure: true })

    voice.onMicClick()
    await vi.waitFor(() => expect(voice.state.value).toBe('recording'))
    FakeAudioContext.last!.proc.onaudioprocess?.({
      inputBuffer: { getChannelData: () => new Float32Array(1600).fill(0.2) },
    })
    voice.stopAndSend()
    await vi.waitFor(() => expect(voice.state.value).toBe('error'))

    expect(voice.errorText.value).toContain('API Key')
    expect(voice.errorText.value).not.toContain('录音未送达')
    expect(voice.errorText.value).not.toContain('(语音)')
    expect(onTranscribed).not.toHaveBeenCalled()
    const init = (fetchMock.mock.calls[0] as unknown[])[1] as RequestInit
    const bodyText = new TextDecoder().decode(init.body as Uint8Array)
    expect(bodyText).toContain('name="on_asr_failure"')
    expect(bodyText).toContain('discard')
    voice.dispose()
  })
})
