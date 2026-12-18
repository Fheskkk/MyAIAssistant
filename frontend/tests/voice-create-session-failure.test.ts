/**
 * 首条语音需要先建会话：建会话失败时，用户不会卡在“上传中”或“连接中”。
 */
import { ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useVoiceInput } from '../src/composables/useVoiceInput'
import { useVoiceSession } from '../src/composables/useVoiceSession'
import { __clearProfileResetHandlersForTests } from '../src/stores/profileActivity'

class FakeWebSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static instances: FakeWebSocket[] = []
  readyState = FakeWebSocket.OPEN
  close = vi.fn()
  send = vi.fn()
  addEventListener = vi.fn()
  removeEventListener = vi.fn()
  constructor(_url: string) {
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

beforeEach(() => {
  __clearProfileResetHandlersForTests()
  FakeWebSocket.instances = []
  FakeAudioContext.last = null
  vi.stubGlobal('WebSocket', FakeWebSocket)
  vi.stubGlobal('AudioContext', FakeAudioContext)
})

afterEach(() => {
  __clearProfileResetHandlersForTests()
  delete (navigator as { mediaDevices?: unknown }).mediaDevices
  vi.unstubAllGlobals()
})

describe('建会话失败时的语音', () => {
  it('整段录音：建会话失败时显示“录音未送达”并回到可重录，不发起上传', async () => {
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia: vi.fn(async () => fakeMediaStream()) },
    })
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const voice = useVoiceInput({
      getSessionId: () => '',
      ensureSession: async () => {
        throw new Error('HTTP 500')
      },
      onSessionEstablished: vi.fn(),
      onTranscribed: vi.fn(),
      onRefocus: vi.fn(),
    })

    voice.onMicClick()
    await vi.waitFor(() => expect(voice.state.value).toBe('recording'))
    FakeAudioContext.last?.processor.onaudioprocess?.({
      inputBuffer: { getChannelData: () => new Float32Array(1600) },
    })
    voice.stopAndSend()
    expect(voice.state.value).toBe('uploading')

    await vi.waitFor(() => expect(voice.state.value, '建会话失败后不应一直停在上传中').toBe('error'))
    expect(voice.errorKind.value).toBe('upload')
    expect(voice.errorText.value).toContain('录音未送达')
    expect(voice.errorText.value).toContain('HTTP 500')
    expect(voice.overlayVisible.value, '错误条应显示在录音浮层里').toBe(true)
    expect(fetchMock, '没有会话时不应把录音发出去').not.toHaveBeenCalled()

    voice.dispose()
  })

  it('实时语音：建会话失败时 start 返回 false 并回到空闲，调用方可改走整段录音', async () => {
    const session = useVoiceSession({
      sessionId: ref(''),
      vad: 'off',
      ensureSession: async () => {
        throw new Error('HTTP 500')
      },
    })

    await expect(session.start(), 'start 应返回 false 交还给整段录音，而不是抛错').resolves.toBe(false)
    expect(session.state.value, '建会话失败后不应一直停在连接中').toBe('idle')
    expect(FakeWebSocket.instances, '没有会话时不应打开上行连接').toHaveLength(0)

    session.dispose()
  })
})
