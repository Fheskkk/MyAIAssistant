/**
 * 单时间线语音：整段录音直接 POST /audio、实时语音直接连 /stream/audio。
 * 客户端不再建会话、不再提交 session_id；上传失败回可重录状态。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/composables/useAudioCapture', () => ({
  useAudioCapture: () => ({
    sampleRate: { value: 16000 },
    start: vi.fn(async () => undefined),
    stop: vi.fn(async () => undefined),
  }),
}))

import { useVoiceInput } from '../src/composables/useVoiceInput'
import { useVoiceSession } from '../src/composables/useVoiceSession'
import { setApiBase } from '../src/api/client'
import { __clearProfileResetHandlersForTests } from '../src/stores/profileActivity'

class FakeWebSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static instances: FakeWebSocket[] = []
  readyState = FakeWebSocket.OPEN
  url: string
  close = vi.fn()
  send = vi.fn()
  addEventListener = vi.fn()
  removeEventListener = vi.fn()
  constructor(url: string) {
    this.url = url
    FakeWebSocket.instances.push(this)
  }
}

/** 最小的 AudioContext 替身：只够 useVoiceInput 进入录音态并送入一段 PCM。 */
class FakeAudioContext {
  static last: FakeAudioContext | null = null
  destination = {}
  processor = { onaudioprocess: null as ((event: unknown) => void) | null, connect: vi.fn(), disconnect: vi.fn() }
  constructor(_options?: unknown) {
    FakeAudioContext.last = this
  }
  createMediaStreamSource() {
    return { connect: vi.fn(), disconnect: vi.fn() }
  }
  createScriptProcessor() {
    return this.processor
  }
  close() {
    return Promise.resolve()
  }
}

function fakeMediaStream() {
  const track = { addEventListener: vi.fn(), stop: vi.fn() }
  return { getTracks: () => [track], addEventListener: vi.fn() }
}

function bodyText(body: BodyInit | null | undefined): string {
  if (!(body instanceof Uint8Array)) return String(body ?? '')
  return new TextDecoder().decode(body)
}

beforeEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase('http://assistant.test')
  FakeWebSocket.instances = []
  FakeAudioContext.last = null
  vi.stubGlobal('WebSocket', FakeWebSocket)
  vi.stubGlobal('AudioContext', FakeAudioContext)
  vi.stubGlobal('navigator', { ...navigator, mediaDevices: { getUserMedia: vi.fn(async () => fakeMediaStream()) } })
})

afterEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase(undefined)
  vi.unstubAllGlobals()
})

describe('单时间线语音', () => {
  it('整段录音直接 POST /audio：multipart 只有 file，不提交 session_id', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ content: '你好', event_id: 'evt_audio_1' }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    const onTranscribed = vi.fn()
    const voice = useVoiceInput({ onTranscribed, onRefocus: vi.fn() })

    voice.onMicClick()
    await vi.waitFor(() => expect(voice.state.value).toBe('recording'))
    FakeAudioContext.last?.processor.onaudioprocess?.({
      inputBuffer: { getChannelData: () => new Float32Array(1600) },
    })
    voice.stopAndSend()
    await vi.waitFor(() => expect(voice.state.value).toBe('idle'))

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(String(url)).toContain('/audio')
    expect(bodyText(init.body)).not.toContain('session_id')
    expect(bodyText(init.body)).not.toContain('session')
    expect(onTranscribed).toHaveBeenCalledWith('你好', 'evt_audio_1')
    voice.dispose()
  })

  it('上传失败（非 2xx）：显示录音未送达并可重新录音', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ detail: 'ASR 挂了' }), { status: 500 }))
    vi.stubGlobal('fetch', fetchMock)
    const voice = useVoiceInput({ onTranscribed: vi.fn(), onRefocus: vi.fn() })

    voice.onMicClick()
    await vi.waitFor(() => expect(voice.state.value).toBe('recording'))
    FakeAudioContext.last?.processor.onaudioprocess?.({
      inputBuffer: { getChannelData: () => new Float32Array(1600) },
    })
    voice.stopAndSend()
    await vi.waitFor(() => expect(voice.state.value).toBe('error'))
    expect(voice.errorKind.value).toBe('upload')
    expect(voice.errorText.value).toContain('录音未送达')
    expect(voice.errorText.value).toContain('ASR 挂了')
    voice.dispose()
  })

  it('实时语音直接连接 /stream/audio（不建会话、不携带会话编号）', async () => {
    const session = useVoiceSession({ vad: 'off' })
    const started = await session.start()
    expect(started).toBe(true)
    expect(session.state.value).toBe('recording')
    expect(FakeWebSocket.instances).toHaveLength(1)
    const url = new URL(FakeWebSocket.instances[0].url)
    expect(url.pathname).toBe('/stream/audio')
    expect(url.pathname).not.toContain('ses_')
    session.dispose()
  })
})
