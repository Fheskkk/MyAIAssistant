/**
 * 悬浮窗连续语音的失败原因闭环（用真实 useVoiceSession + Vue watch，驱动完整收音/收尾/重听循环）。
 *
 * 保护的用户行为：
 * 1. 悬浮窗「开始语音对话」失败时给出具体原因（如未配识别模型、密钥未填），不是「再点一次试试」；
 * 2. 连续对话里「没听清」会自动重新收音；密钥错误/超时等真实故障停止循环并留下原因，不无限重试烧钱；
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

/** 驱动真实客户端 VAD：先说几句有声，再静音触发自动收尾。 */
function speakAndPause(): void {
  const loud = new Int16Array(1600).fill(12000) // -8 dBFS > -40 dB 阈值
  const quiet = new Int16Array(1600) // 静音
  for (let i = 0; i < 6; i += 1) captureControl.onFrame?.(loud)
  for (let i = 0; i < 14; i += 1) captureControl.onFrame?.(quiet)
}

async function waitForFirstUplink(): Promise<FakeWS> {
  await vi.waitFor(() => expect(FakeWS.instances.length).toBeGreaterThan(0))
  return FakeWS.instances[0]
}

beforeEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase('http://assistant.test')
  FakeWS.instances = []
  downlinkInstances.length = 0
  captureControl.onFrame = null
  vi.stubGlobal('WebSocket', FakeWS)
})

afterEach(() => {
  __clearProfileResetHandlersForTests()
  setApiBase(undefined)
  vi.unstubAllGlobals()
})

describe('悬浮窗连续语音失败提示', () => {
  it('首轮语音未绑识别模型被 1013 拒绝时，notice 写明去设置绑定 asr，不说「再点一次试试」', async () => {
    const overlay = useOverlayConversation()
    const startP = overlay.start()
    const uplink = await waitForFirstUplink()
    uplink.open()
    await Promise.resolve()
    uplink.closeFromServer(1013, 'asr_not_configured')
    await startP
    await settle()

    expect(overlay.state.value).toBe('idle')
    expect(overlay.notice.value).toContain('尚未配置语音识别模型')
    expect(overlay.notice.value).toContain('语音服务')
    expect(overlay.notice.value).not.toContain('再点一次试试')
    overlay.dispose()
  })

  it('首轮密钥没设（reason=asr_key_missing）时 notice 指明密钥未设置', async () => {
    const overlay = useOverlayConversation()
    const startP = overlay.start()
    const uplink = await waitForFirstUplink()
    uplink.open()
    await Promise.resolve()
    uplink.closeFromServer(1013, 'asr_key_missing')
    await startP
    await settle()

    expect(overlay.state.value).toBe('idle')
    expect(overlay.notice.value).toContain('API Key')
    overlay.dispose()
  })

  it('「没听清」自动重新收音且保留提示；随后识别密钥失败停止循环不再开新连接并写明原因', async () => {
    const overlay = useOverlayConversation()
    const startP = overlay.start()
    const first = await waitForFirstUplink()
    first.open()
    await startP
    await settle()
    expect(overlay.state.value).toBe('listening')

    // 第一轮：自动停顿收尾 → 服务端报 asr_empty（丢弃、不触发 AI）→ 应自动重开一条上行
    speakAndPause()
    await vi.waitFor(() => expect(first.sentText.some((t) => t.includes('"end"'))).toBe(true))
    expect(overlay.notice.value).toBe('')

    first.receiveFromServer({ type: 'speech_notice', kind: 'asr', code: 'asr_empty', message: '没有识别到说话声，请再说一次' })
    first.closeFromServer(1000, 'asr_empty')
    await settle(30)

    expect(FakeWS.instances.length, 'asr_empty 后应自动重新建立一条收音连接').toBe(2)
    const second = FakeWS.instances[1]
    second.open()
    await settle(30)
    expect(overlay.state.value, '自动重听成功后回到聆听中').toBe('listening')
    expect(overlay.notice.value).toContain('没有识别到说话声')

    // 第二轮：真实上游故障（密钥无效）→ 必须结束连续会话、不再重试，并留下原因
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

  it('TTS 播报失败通知只写进 notice 提示，不打断聆听也不重开连接', async () => {
    const overlay = useOverlayConversation()
    const startP = overlay.start()
    const first = await waitForFirstUplink()
    first.open()
    await startP
    await settle()
    expect(overlay.state.value).toBe('listening')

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
