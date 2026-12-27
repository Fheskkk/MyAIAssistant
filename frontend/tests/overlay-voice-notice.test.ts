/**
 * 悬浮窗连续语音的失败原因闭环（用真实 useVoiceSession + Vue watch，驱动完整收音/收尾/重听循环）。
 *
 * 保护的用户行为：
 * 1. 悬浮窗「开始语音对话」时若未绑识别模型/未填密钥，立刻给出具体原因；
 * 2. 连续对话里「没听清」会自动回到聆听；密钥错误停止循环并留下原因，不无限重试；
 * 3. AI 回复的语音播报失败只提示原因，不打断正在进行的连续对话。
 */
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { captureControl, downlinkInstances } = vi.hoisted(() => ({
  captureControl: { onFrame: null as null | ((pcm: Int16Array) => void) },
  downlinkInstances: [] as Array<{ handlers: Record<string, (...args: never[]) => void> }>,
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
  isPlaying: () => false,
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
  }

  close(): void {
    this.readyState = 3
  }
}

async function settle(rounds = 15): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve()
    await nextTick()
  }
}

/** 说几句有声让本地 VAD 判定开口（连续模式开口才建立上行连接）。 */
function speakFrames(): void {
  const loud = new Int16Array(1600).fill(12000)
  for (let i = 0; i < 4; i += 1) captureControl.onFrame?.(loud)
}

/** 先说几句有声，再静音触发自动收尾。 */
function speakAndPause(): void {
  const loud = new Int16Array(1600).fill(12000)
  const quiet = new Int16Array(1600)
  for (let i = 0; i < 6; i += 1) captureControl.onFrame?.(loud)
  for (let i = 0; i < 14; i += 1) captureControl.onFrame?.(quiet)
}

async function startAndSpeak(): Promise<{ overlay: ReturnType<typeof useOverlayConversation>; uplink: FakeWS }> {
  const overlay = useOverlayConversation()
  const startP = overlay.start()
  await vi.waitFor(() => expect(captureControl.onFrame).not.toBeNull())
  speakFrames()
  const uplink = FakeWS.instances[0]
  if (!uplink) throw new Error('说话后未建立上行连接')
  uplink.open()
  await startP
  await settle()
  return { overlay, uplink }
}

beforeEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase('http://assistant.test')
  FakeWS.instances = []
  downlinkInstances.length = 0
  captureControl.onFrame = null
  vi.stubGlobal('WebSocket', FakeWS)
  // 默认模拟已配置 ASR 与密钥的正常服务端；具体用例可覆盖 fetch 响应
  vi.stubGlobal('fetch', vi.fn(async (input: unknown) => {
    const url = String(input)
    if (url.includes('config/speech/roles')) {
      return new Response(JSON.stringify({ roles: { asr: 'deepseek/asr' } }), { status: 200 })
    }
    if (url.includes('config/speech/providers')) {
      return new Response(JSON.stringify({ providers: [{ name: 'deepseek', api_key_set: true }] }), { status: 200 })
    }
    return new Response(JSON.stringify({ params: {} }), { status: 200 })
  }))
})

afterEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase(undefined)
  vi.unstubAllGlobals()
})

describe('悬浮窗连续语音失败提示', () => {
  it('未绑识别模型时启动预检即提示去设置绑定 asr，不进入空等状态', async () => {
    vi.mocked(fetch).mockImplementation(async (input: unknown) => {
      const url = String(input)
      if (url.includes('config/speech/roles')) {
        return new Response(JSON.stringify({ roles: { asr: '' } }), { status: 200 })
      }
      return new Response(JSON.stringify({ providers: [] }), { status: 200 })
    })
    const overlay = useOverlayConversation()
    await overlay.start()
    await vi.waitFor(() => expect(overlay.state.value).toBe('idle'))
    expect(overlay.notice.value).toContain('尚未配置语音识别模型')
    expect(overlay.notice.value).toContain('语音服务')
    expect(overlay.notice.value).not.toContain('再点一次试试')
    overlay.dispose()
  })

  it('未填密钥（api_key_set=false）时启动预检即指明密钥未设置', async () => {
    vi.mocked(fetch).mockImplementation(async (input: unknown) => {
      const url = String(input)
      if (url.includes('config/speech/roles')) {
        return new Response(JSON.stringify({ roles: { asr: 'deepseek/asr' } }), { status: 200 })
      }
      if (url.includes('config/speech/providers')) {
        return new Response(JSON.stringify({ providers: [{ name: 'deepseek', api_key_set: false }] }), { status: 200 })
      }
      return new Response(JSON.stringify({ params: {} }), { status: 200 })
    })
    const overlay = useOverlayConversation()
    await overlay.start()
    await vi.waitFor(() => expect(overlay.state.value).toBe('idle'))
    expect(overlay.notice.value).toContain('API Key')
    overlay.dispose()
  })

  it('说话后上行被 1013 拒绝（asr_not_configured）时 notice 写明原因并停止', async () => {
    // 预检接口模拟旧服务端不可读：退回上行真实拒绝结果
    vi.mocked(fetch).mockRejectedValue(new Error('offline'))
    const overlay = useOverlayConversation()
    const startP = overlay.start()
    await vi.waitFor(() => expect(captureControl.onFrame).not.toBeNull())
    speakFrames()
    const uplink = FakeWS.instances[0]
    uplink.open()
    await Promise.resolve()
    uplink.closeFromServer(1013, 'asr_not_configured')
    await startP
    await settle()

    expect(overlay.state.value).toBe('idle')
    expect(overlay.notice.value).toContain('尚未配置语音识别模型')
    overlay.dispose()
  })

  it('「没听清」自动回到聆听（未开口不再开上行）；随后密钥失败停止循环并写明原因', async () => {
    const { overlay, uplink: first } = await startAndSpeak()
    expect(overlay.state.value).toBe('listening')

    speakAndPause()
    await vi.waitFor(() => expect(first.sentText.some((t) => t.includes('"end"'))).toBe(true))

    first.receiveFromServer({ type: 'speech_notice', kind: 'asr', code: 'asr_empty', message: '没有识别到说话声，请再说一次' })
    first.closeFromServer(1000, 'asr_empty')
    await settle(30)

    expect(overlay.state.value, 'asr_empty 后回到聆听状态').toBe('listening')
    expect(overlay.notice.value).toContain('没有识别到说话声')
    expect(FakeWS.instances.length, '重听处于纯沉默期不应空开新上行连接').toBe(1)

    // 用户再次说话 → 建立第二条上行 → 密钥硬故障 → 停止循环
    speakFrames()
    await vi.waitFor(() => expect(FakeWS.instances.length).toBe(2))
    const second = FakeWS.instances[1]
    second.open()
    await settle(20)
    speakAndPause()
    await vi.waitFor(() => expect(second.sentText.some((t) => t.includes('"end"'))).toBe(true))
    second.receiveFromServer({ type: 'speech_notice', kind: 'asr', code: 'asr_auth_failed', message: '语音识别失败：API Key 无效或没有权限' })
    second.closeFromServer(1000, 'asr_auth_failed')
    await settle(40)

    expect(FakeWS.instances.length, '密钥无效等硬故障不得无限自动重试').toBe(2)
    expect(overlay.state.value, '硬故障结束后状态回到 idle').toBe('idle')
    expect(overlay.notice.value).toContain('API Key')
    overlay.dispose()
  })

  it('TTS 播报失败通知只写进 notice 提示，不打断聆听', async () => {
    const { overlay } = await startAndSpeak()
    const downlink = downlinkInstances[downlinkInstances.length - 1]
    expect(typeof downlink.handlers.onSpeechNotice, '下行应挂接 speech_notice 回调').toBe('function')
    downlink.handlers.onSpeechNotice?.({ kind: 'tts', code: 'tts_timeout', message: '语音播报失败：语音合成超时（文字回复不受影响）' } as never)
    await settle()

    expect(overlay.notice.value).toContain('语音合成超时')
    expect(overlay.state.value, '播报失败不能掐断正在进行的语音对话').toBe('listening')
    expect(FakeWS.instances.length).toBe(1)
    overlay.dispose()
  })
})
