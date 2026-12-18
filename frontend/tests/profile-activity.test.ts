/**
 * 切换档案时上行 WS 与在途上传的取消（与语音播放停止互补）。
 */
import { ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/composables/useVoiceInput', () => ({
  buildMultipartBody: () => ({ body: new Uint8Array(0), contentType: 'multipart/form-data' }),
  readErrorDetail: async () => '',
}))

vi.mock('../src/composables/useAudioCapture', () => ({
  useAudioCapture: () => ({
    sampleRate: { value: 16000 },
    start: vi.fn(async () => undefined),
    stop: vi.fn(async () => undefined),
  }),
}))

import { useImageUpload } from '../src/composables/useImageUpload'
import { useVoiceSession } from '../src/composables/useVoiceSession'
import { setApiBase } from '../src/api/client'
import {
  __clearProfileResetHandlersForTests,
  profileResetHandlerCount,
  registerProfileResetHandler,
  runProfileResetHandlers,
} from '../src/stores/profileActivity'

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

async function flush(count = 12): Promise<void> {
  for (let index = 0; index < count; index += 1) await Promise.resolve()
}

beforeEach(() => {
  __clearProfileResetHandlersForTests()
  FakeWebSocket.instances = []
  // 桌面-only 无同源回退，测试显式给后端 base（fetch 仍为替身）。
  setApiBase('http://assistant.test')
  vi.stubGlobal('WebSocket', FakeWebSocket)
})

afterEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase(undefined)
  vi.unstubAllGlobals()
})

describe('档案切换清理', () => {
  it('登记的回调在 runProfileResetHandlers 时全部执行，注销后不再执行', () => {
    const first = vi.fn()
    const second = vi.fn()
    const unregister = registerProfileResetHandler(first)
    registerProfileResetHandler(second)

    expect(profileResetHandlerCount()).toBe(2)
    runProfileResetHandlers()
    expect(first).toHaveBeenCalledTimes(1)
    expect(second).toHaveBeenCalledTimes(1)

    unregister()
    expect(profileResetHandlerCount()).toBe(1)
    runProfileResetHandlers()
    expect(first).toHaveBeenCalledTimes(1)
    expect(second).toHaveBeenCalledTimes(2)
  })

  it('图片上传中切换档案：abort 在途请求并回到 idle', async () => {
    let uploadSignal: AbortSignal | undefined
    vi.stubGlobal('fetch', vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      uploadSignal = init?.signal ?? undefined
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          reject(new DOMException('Aborted', 'AbortError'))
        })
      })
    }))

    const uploader = useImageUpload({
      getSessionId: () => '',
      onSessionEstablished: () => undefined,
      onAccepted: () => undefined,
    })
    const file = {
      type: 'image/png',
      size: 8,
      name: 'a.png',
      arrayBuffer: async () => new ArrayBuffer(8),
    } as unknown as File

    const pending = uploader.upload(file)
    await flush()
    expect(uploader.state.value).toBe('uploading')
    expect(uploadSignal?.aborted).toBe(false)

    runProfileResetHandlers()
    await pending

    expect(uploadSignal?.aborted).toBe(true)
    expect(uploader.state.value).toBe('idle')
    uploader.dispose()
  })

  it('实时语音录音中切换档案：关闭上行 WS、停止采集且不触发 onFinal', async () => {
    const sessionId = ref('ses_1')
    const onFinal = vi.fn()
    const session = useVoiceSession({
      sessionId,
      onFinal,
      vad: 'off',
      ensureSession: async () => 'ses_1',
    })

    const started = await session.start()
    expect(started).toBe(true)
    expect(session.state.value).toBe('recording')
    const socket = FakeWebSocket.instances[0]

    runProfileResetHandlers()

    expect(session.state.value).toBe('idle')
    expect(socket.close).toHaveBeenCalledWith(1000, 'profile switch')
    expect(onFinal).not.toHaveBeenCalled()
    session.dispose()
  })
})
