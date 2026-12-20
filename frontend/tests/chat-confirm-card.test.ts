/**
 * 确认卡终态（ws-protocol.md §2.5 / §9.1）：
 * 1. 提交后不乐观标「已确认」——卡片终态只来自 `POST /chat` 响应的 `confirm`
 *    或 WS `confirm_result`；
 * 2. 五种终态（executed/rejected/expired/failed/unknown）都有明确文案；
 * 3. WS 断线（收不到帧）时，POST 响应仍能更新卡片；
 * 4. 响应缺 `confirm` 时保持待确认并提示「等回执」，可再次提交（幂等）；
 * 5. 请求在途时重复点击不会重复发请求。
 *
 * 只打桩 WS/语音/路由与 apiRequest；确认卡逻辑走真实组件。
 */
import { createApp, h, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  apiRequest: vi.fn(),
  createSession: vi.fn(async () => 'sess_1'),
}))

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return {
    ...actual,
    apiRequest: mocks.apiRequest,
    createSession: mocks.createSession,
    currentApiBase: () => 'http://assistant.test/',
  }
})

const routeState = vi.hoisted(() => ({ query: {} as Record<string, string> }))

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

const streamHandlers = vi.hoisted(() => ({
  current: null as Record<string, (...args: unknown[]) => void> | null,
}))

const FakeStreamConnection = vi.hoisted(() => {
  return class {
    session: string
    constructor(session: string, handlers: Record<string, (...args: unknown[]) => void>) {
      this.session = session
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

const EMPTY_HISTORY = {
  messages: [], has_more: false, next_before: null, oldest_ts: '', oldest_id: '',
}

const server = {
  /** 下一次 POST /chat 的响应体 */
  chatResponse: {} as Record<string, unknown>,
  /** POST /chat 请求体（按顺序） */
  chatBodies: [] as Array<Record<string, unknown>>,
  /** 非空 = 挂起 POST /chat，直到 releaseChat() */
  holdChat: false,
  releaseChat: null as null | (() => void),
}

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

function pushConfirmRequest(proposalId: string, question = '把临时资料「笔记.md」转入长期知识库吗？'): void {
  streamHandlers.current?.onConfirmRequest?.({
    id: proposalId,
    proposalId,
    question,
    options: ['确认', '取消'],
    title: '请确认',
  })
}

function pushConfirmResult(
  proposalId: string,
  status: string,
  message: string,
): void {
  streamHandlers.current?.onConfirmResult?.({
    proposalId,
    id: proposalId,
    status,
    message,
  })
}

function card(host: HTMLElement): HTMLElement {
  const element = host.querySelector('[data-testid="confirm-card"]') as HTMLElement | null
  expect(element).toBeTruthy()
  return element as HTMLElement
}

function clickOption(host: HTMLElement, label: string): void {
  const button = [...card(host).querySelectorAll('button')]
    .find((item) => item.textContent?.trim() === label)
  expect(button).toBeTruthy()
  ;(button as HTMLButtonElement).click()
}

function chatCalls(): Array<Record<string, unknown>> {
  return server.chatBodies
}

function releaseChat(): void {
  const release = server.releaseChat
  server.releaseChat = null
  server.holdChat = false
  release?.()
}

beforeEach(() => {
  mocks.apiRequest.mockReset()
  mocks.createSession.mockClear()
  // 单会话窗：挂载即建立 WS（FakeStreamConnection 把 handlers 暴露给测试）
  routeState.query = { session: 'sess_1' }
  streamHandlers.current = null
  server.chatResponse = {}
  server.chatBodies = []
  server.holdChat = false
  server.releaseChat = null

  mocks.apiRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
    if (path.startsWith('history?')) return EMPTY_HISTORY
    if (path === 'knowledge/libraries') return { libraries: [] }
    if (method === 'POST' && path === 'chat') {
      server.chatBodies.push((body ?? {}) as Record<string, unknown>)
      if (server.holdChat) {
        await new Promise<void>((resolve) => { server.releaseChat = resolve })
      }
      return server.chatResponse
    }
    return {}
  })
})

afterEach(() => {
  routeState.query = {}
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('确认卡终态只认服务端回执', () => {
  it('POST 响应带 confirm.executed：卡片按回执显示，提案 id 原样回传', async () => {
    const host = mount()
    await flush()
    pushConfirmRequest('prop_1')
    await flush()

    server.chatResponse = {
      session_id: 'sess_1',
      status: 'accepted',
      consumed: true,
      confirm: { proposal_id: 'prop_1', status: 'executed', message: '已确认并执行。' },
    }
    clickOption(host, '确认')
    await settle()

    expect(card(host).dataset.confirmStatus).toBe('executed')
    expect(card(host).textContent).toContain('已确认并执行。')
    expect(card(host).textContent).toContain('已确认')
    expect(card(host).querySelectorAll('button')).toHaveLength(0)

    expect(chatCalls()).toHaveLength(1)
    const action = chatCalls()[0].interactive_action as Record<string, unknown>
    expect(action.action_id).toBe('prop_1')
    expect(action.payload).toEqual({ value: { proposal_id: 'prop_1', accepted: true } })
  })

  it('拒绝：响应 confirm.rejected + 服务端中文说明', async () => {
    const host = mount()
    await flush()
    pushConfirmRequest('prop_2')
    await flush()
    server.chatResponse = {
      confirm: { proposal_id: 'prop_2', status: 'rejected', message: '已拒绝，未执行任何改动。' },
    }
    clickOption(host, '取消')
    await settle()

    expect(card(host).dataset.confirmStatus).toBe('rejected')
    expect(card(host).textContent).toContain('已拒绝，未执行任何改动。')
    const action = chatCalls()[0].interactive_action as Record<string, unknown>
    expect(action.payload).toEqual({ value: { proposal_id: 'prop_2', accepted: false } })
  })

  it('WS 断线：收不到 confirm_result 时，POST 响应仍更新终态（failed）', async () => {
    const host = mount()
    await flush()
    pushConfirmRequest('prop_3')
    await flush()
    // 模拟 WS 已断：不下发任何 onConfirmResult
    server.chatResponse = {
      confirm: { proposal_id: 'prop_3', status: 'failed', message: '已确认但执行失败。' },
    }
    clickOption(host, '确认')
    await settle()

    expect(card(host).dataset.confirmStatus).toBe('failed')
    expect(card(host).textContent).toContain('已确认但执行失败。')
  })

  it('响应缺 confirm：不乐观标已确认，保持待确认并提示等回执；后可再次提交', async () => {
    const host = mount()
    await flush()
    pushConfirmRequest('prop_4')
    await flush()

    server.chatResponse = { session_id: 'sess_1', status: 'accepted', consumed: true }
    clickOption(host, '确认')
    await settle()

    expect(card(host).dataset.confirmStatus).toBe('pending')
    expect(card(host).textContent).not.toContain('已确认并执行')
    expect(host.querySelector('[data-testid="confirm-pending-hint"]')).toBeTruthy()
    expect(card(host).querySelectorAll('button').length).toBeGreaterThan(0)

    // 断线期间再点一次（服务端幂等），这次响应带回原终态
    server.chatResponse = {
      confirm: { proposal_id: 'prop_4', status: 'executed', message: '已确认并执行。' },
    }
    clickOption(host, '确认')
    await settle()
    expect(chatCalls()).toHaveLength(2)
    expect(card(host).dataset.confirmStatus).toBe('executed')
    expect(host.querySelector('[data-testid="confirm-pending-hint"]')).toBeNull()

    // 已到终态后按钮不再出现，避免重复提交
    expect(card(host).querySelectorAll('button')).toHaveLength(0)
  })

  it.each([
    ['expired', '确认已超时，未执行任何改动。'],
    ['unknown', '没有找到这次确认的有效记录，未执行任何改动。'],
  ])('失效/重复确认的 %s 终态有明确提示', async (status, message) => {
    const host = mount()
    await flush()
    const proposalId = `prop_${status}`
    pushConfirmRequest(proposalId)
    await flush()
    pushConfirmResult(proposalId, status, message)
    await flush()

    expect(card(host).dataset.confirmStatus).toBe(status)
    expect(card(host).textContent).toContain(message)
    expect(card(host).querySelectorAll('button')).toHaveLength(0)
  })

  it('同一提案的 confirm_request 重复到达不重复开卡', async () => {
    const host = mount()
    await flush()
    pushConfirmRequest('prop_5')
    pushConfirmRequest('prop_5')
    await flush()
    expect(host.querySelectorAll('[data-testid="confirm-card"]')).toHaveLength(1)
  })

  it('请求在途时重复点击不会重复发请求', async () => {
    const host = mount()
    await flush()
    pushConfirmRequest('prop_6')
    await flush()

    server.holdChat = true
    server.chatResponse = {
      confirm: { proposal_id: 'prop_6', status: 'executed', message: '已确认并执行。' },
    }
    clickOption(host, '确认')
    await flush()
    expect(chatCalls()).toHaveLength(1)

    clickOption(host, '确认')
    await flush()
    expect(chatCalls()).toHaveLength(1)

    releaseChat()
    await settle()
    expect(card(host).dataset.confirmStatus).toBe('executed')
  })
})
