import { createApp, h, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * ChatView「AI 回答期间输入与发送」：
 * 1. 回答中输入框不被锁死，没发出去的草稿在回答结束后保留、可直接发送；
 * 2. 回答中可以补充发送新消息（服务端排队依次处理）；排队消息不顶掉当前在跑轮，
 *    「停止」仍停当前这一轮，本轮终态正常收口，下一轮开始输出后运行态与停止目标正确衔接。
 *
 * 只打桩 WS/语音/路由等重依赖，数据面用真实 apiRequest 替身驱动。
 */

const mocks = vi.hoisted(() => ({
  apiRequest: vi.fn(),
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return {
    ...actual,
    apiRequest: mocks.apiRequest,
    currentApiBase: () => 'http://assistant.test/',
  }
})

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: {} }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

const streamHandlers = vi.hoisted(() => ({ current: null as Record<string, (...args: unknown[]) => void> | null }))

const FakeStreamConnection = vi.hoisted(() => {
  return class {
    constructor(handlers: Record<string, (...args: unknown[]) => void>) {
      streamHandlers.current = handlers
    }
    connect(): void {}
    dispose(): void {}
    sendText(): void {}
  }
})

vi.mock('../src/ws/stream', () => ({
  StreamConnection: FakeStreamConnection,
}))

vi.mock('../src/composables/useVoiceInput', () => ({
  useVoiceInput: () => ({
    state: { value: 'idle' },
    elapsedLabel: { value: '' },
    overlayVisible: { value: false },
    overlayMounted: { value: false },
    overlayFace: { value: null },
    degraded: { value: true },
    inlineError: { value: '' },
    errorKind: { value: 'none' },
    errorText: { value: '' },
    autoStopped: { value: false },
    interrupted: { value: false },
    onMicClick: vi.fn(),
    cancel: vi.fn(),
    dispose: vi.fn(),
  }),
}))

vi.mock('../src/composables/useVoiceSession', () => ({
  useVoiceSession: () => ({
    state: { value: 'idle' },
    start: vi.fn(async () => false),
    stop: vi.fn(async () => {}),
    dispose: vi.fn(),
  }),
}))

vi.mock('../src/composables/useAudioCapture', () => ({
  audioWorkletSupported: () => false,
}))

vi.mock('../src/composables/useImageUpload', () => ({
  IMAGE_ACCEPT: 'image/png',
  useImageUpload: () => ({
    state: { value: 'idle' },
    errorKind: { value: 'none' },
    errorText: { value: '' },
    dispose: vi.fn(),
  }),
}))

import ChatView from '../src/views/ChatView.vue'

let mounted: ReturnType<typeof createApp> | null = null

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(ChatView)
  mounted.component('router-link', { render() { return h('a') } })
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  await nextTick()
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
  await nextTick()
}

async function settle(): Promise<void> {
  await flush()
  await new Promise<void>((resolve) => setTimeout(resolve, 0))
  await flush()
}

/** 模拟服务端已落账的用户消息（POST 即落账，快照里带 event_id 供停止定位 turn_ref）。 */
const server = {
  persisted: [] as Array<Record<string, unknown>>,
  postedTexts: [] as string[],
  stoppedTurnRefs: [] as string[],
  seq: 0,
}

function installServer(): void {
  server.persisted = []
  server.postedTexts = []
  server.stoppedTurnRefs = []
  server.seq = 0
  mocks.apiRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
    if (method === 'POST' && path === 'chat') {
      const payload = (body ?? {}) as { text?: string; client_message_id?: string }
      server.seq += 1
      const turnRef = `turn_${server.seq}`
      const text = String(payload.text ?? '')
      server.postedTexts.push(text)
      server.persisted.push({
        event_id: turnRef,
        ts: new Date(Date.now() - 10_000 + server.seq).toISOString(),
        role: 'user',
        content: text,
        channel: 'web',
        session_id: 'sess_1',
        client_message_id: payload.client_message_id,
      })
      return { status: 'accepted', turn_ref: turnRef }
    }
    if (method === 'POST' && path === 'chat/stop') {
      const turnRef = String((body as { turn_ref?: unknown } | undefined)?.turn_ref ?? '')
      server.stoppedTurnRefs.push(turnRef)
      return { status: 'accepted', turn_ref: turnRef }
    }
    if (path.startsWith('history?')) {
      return {
        messages: server.persisted.slice().reverse(),
        has_more: false,
        next_before: null,
        total: server.persisted.length,
      }
    }
    if (path === 'knowledge/libraries') return { libraries: [] }
    return {}
  })
}

function inputArea(host: HTMLElement): HTMLTextAreaElement {
  return host.querySelector('[data-testid="chat-input"]') as HTMLTextAreaElement
}

function sendButton(host: HTMLElement): HTMLButtonElement {
  return host.querySelector('[data-testid="chat-send"]') as HTMLButtonElement
}

function stopButton(host: HTMLElement): HTMLButtonElement | null {
  return host.querySelector('[data-testid="chat-stop"]')
}

async function typeDraft(host: HTMLElement, text: string): Promise<void> {
  const textarea = inputArea(host)
  textarea.value = text
  textarea.dispatchEvent(new Event('input'))
  await flush()
}

async function clickSend(host: HTMLElement): Promise<void> {
  sendButton(host).dispatchEvent(new Event('click'))
  await settle()
}

beforeEach(() => {
  mocks.apiRequest.mockReset()
  streamHandlers.current = null
  installServer()
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('ChatView 回答期间输入与发送', () => {
  it('AI 回答期间输入框可用，没发的草稿在回答结束后保留且能发送', async () => {
    const host = mount()
    await settle()

    await typeDraft(host, '第一个问题')
    await clickSend(host)
    streamHandlers.current?.onDelta?.('正在回答')
    await flush()
    expect(stopButton(host), '第一条发出并进入流式后应处于回答中（显示停止按钮）').not.toBeNull()

    expect(inputArea(host).disabled, 'AI 回答期间输入框不得被禁用').toBe(false)
    await typeDraft(host, '先打好字，等它说完')
    expect(inputArea(host).value).toBe('先打好字，等它说完')

    streamHandlers.current?.onRunState?.({ state: 'completed', sessionId: 'sess_1', turnRef: 'turn_1' })
    await settle()

    expect(inputArea(host).disabled, '回答结束后输入框仍可用').toBe(false)
    expect(inputArea(host).value, '未发送的草稿在回答结束后不被清掉').toBe('先打好字，等它说完')
    expect(sendButton(host).disabled, '回答结束后草稿可直接发送').toBe(false)

    await clickSend(host)
    expect(server.postedTexts).toEqual(['第一个问题', '先打好字，等它说完'])
  })

  it('回答期间可补充发送排队消息：停止仍停当前轮，下一轮输出后停止目标切到新轮', async () => {
    const host = mount()
    await settle()

    await typeDraft(host, '第一个问题')
    await clickSend(host)
    streamHandlers.current?.onDelta?.('第一段回答')
    await flush()

    await typeDraft(host, '补充一句')
    expect(inputArea(host).disabled, '回答期间可以继续打字').toBe(false)
    expect(sendButton(host).disabled, '运行中有草稿时发送按钮可点（排队发送）').toBe(false)
    await clickSend(host)

    expect(server.postedTexts, '第二条消息应发给服务端排队').toEqual(['第一个问题', '补充一句'])
    expect(inputArea(host).value, '第二条发出后输入框清空').toBe('')
    expect(stopButton(host), '第一条仍在执行，停止按钮仍在').not.toBeNull()

    stopButton(host)!.dispatchEvent(new Event('click'))
    await settle()
    expect(server.stoppedTurnRefs, '排队消息不得顶掉当前轮：停止请求仍指向第一轮 turn_1').toEqual(['turn_1'])
    expect(inputArea(host).disabled, '停止确认前（停止中）输入框也不禁用').toBe(false)
    expect(host.querySelector('[data-testid="run-stopped"]'), '未收到终态前不得提前显示已停止').toBeNull()

    streamHandlers.current?.onRunState?.({ state: 'cancelled', sessionId: 'sess_1', turnRef: 'turn_1' })
    await settle()
    expect(host.querySelector('[data-testid="run-stopped"]'), '收到第一轮取消终态后显示已停止').not.toBeNull()

    // 排队的第二轮开始输出：重新进入运行态，停止目标切到第二轮
    streamHandlers.current?.onDelta?.('第二轮回答')
    await settle()
    expect(host.textContent).toContain('第二轮回答')
    const nextStop = stopButton(host)
    expect(nextStop, '第二轮开始输出后恢复显示可点的停止按钮').not.toBeNull()

    nextStop!.dispatchEvent(new Event('click'))
    await settle()
    expect(server.stoppedTurnRefs, '第二轮的停止请求指向第二轮 turn_2').toEqual(['turn_1', 'turn_2'])
  })
})
