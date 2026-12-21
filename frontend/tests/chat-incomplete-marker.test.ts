import { createApp, h, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * ChatView 未完成回复标记：
 * 1. 历史回放中 incomplete:true 的消息显示「未完成」标记，刷新后仍在；
 * 2. run_state(cancelled/failed) 到达后触发一次历史快照刷新，把流式残片
 *    原地升级为服务端落账的 incomplete 消息（historyMerge 的既有收尾分支）；
 * 3. 后面某一轮模型调用失败时，紧跟在未完成回复之后落账的失败提示（execution_failed）
 *    随认领一并显示；没有未完成回复、只落提示时同样认领占位气泡。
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

const routeState = vi.hoisted(() => ({ query: {} as Record<string, string> }))

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

const streamHandlers = vi.hoisted(() => ({ current: null as Record<string, (...args: unknown[]) => void> | null }))
const uploadCallbacks = vi.hoisted(() => ({
  voice: null as { onTranscribed?: (content: string, eventId: string) => void } | null,
  image: null as { onAccepted?: (content: string, assetId: string, eventId: string) => void } | null,
}))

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
  useVoiceInput: (opts: { onTranscribed?: (content: string, eventId: string) => void }) => {
    uploadCallbacks.voice = opts
    return {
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
    }
  },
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
  useImageUpload: (opts: { onAccepted?: (content: string, assetId: string, eventId: string) => void }) => {
    uploadCallbacks.image = opts
    return {
      state: { value: 'idle' },
      errorKind: { value: 'none' },
      errorText: { value: '' },
      dispose: vi.fn(),
    }
  },
}))

import ChatView from '../src/views/ChatView.vue'

let mounted: ReturnType<typeof createApp> | null = null

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(ChatView)
  // 路由被整体打桩，没有注册 router-link：给个空桩，免得每次渲染都打一条解析失败警告
  mounted.component('router-link', { render() { return h('a') } })
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  await nextTick()
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
  await nextTick()
}

// ── 对账场景脚手架：可控的 GET /history?limit=200 全局快照与可前移的时钟 ──

/** 等链式微任务与一个宏任务都落定（对账要经过「等在飞请求、再发请求」多跳）。 */
async function settle(): Promise<void> {
  await flush()
  await new Promise<void>((resolve) => setTimeout(resolve, 0))
  await flush()
}

type HistoryMode = 'ok' | 'fail' | 'hold' | 'junk'

const server = {
  /** 服务端当前已落账的全局快照内容 */
  persisted: [] as unknown[],
  /** 后续全局快照请求的特别指令（先进先出，缺省 ok） */
  modes: [] as HistoryMode[],
  /** 被挂起（在飞）的请求：调用即放行，返回的是请求发出那一刻的快照 */
  held: [] as Array<() => void>,
  /** 全局快照请求已被调用的次数 */
  calls: 0,
  /** POST /chat 带来的发送幂等键（按发送顺序） */
  clientMessageIds: [] as string[],
  /** true = 像真实后端一样，POST /chat 受理时就把用户消息（带同一个幂等键）落账 */
  persistUserOnPost: false,
}

let clockSkew = 0

function installHistoryServer(): void {
  server.persisted = []
  server.modes = []
  server.held = []
  server.calls = 0
  server.clientMessageIds = []
  server.persistUserOnPost = false
  clockSkew = 0
  const realNow = Date.now.bind(Date)
  vi.spyOn(Date, 'now').mockImplementation(() => realNow() + clockSkew)
  mocks.apiRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
    // 对账快照：GET /history?limit=200（单时间线全局快照）
    if (path.startsWith('history?') && path.includes('limit=200')) {
      server.calls += 1
      const mode = server.modes.shift() ?? 'ok'
      // 服务端统一历史按 (ts, event_id) 降序返回；persisted 按落账顺序（升序）维护
      const snapshot = server.persisted.slice().reverse()
      if (mode === 'fail') throw new Error('network down')
      if (mode === 'junk') return { detail: 'not a history snapshot' }
      if (mode === 'hold') await new Promise<void>((resolve) => server.held.push(resolve))
      return {
        messages: snapshot,
        has_more: false,
        next_before: null,
        total: snapshot.length,
      }
    }
    // 时间线首页（GET /history?limit=50）：按已落账内容返回（缺省空历史）
    if (path.startsWith('history?') && path.includes('limit=50')) {
      const snapshot = server.persisted.slice().reverse()
      return {
        messages: snapshot,
        has_more: false,
        next_before: null,
        total: snapshot.length,
      }
    }
    if (path.startsWith('history?')) {
      return { messages: [], has_more: false, next_before: null, total: server.persisted.length }
    }
    if (path === 'knowledge/libraries') return { libraries: [] }
    if (method === 'POST' && path === 'chat') {
      const clientMessageId = String((body as { client_message_id?: unknown } | undefined)?.client_message_id ?? '')
      server.clientMessageIds.push(clientMessageId)
      if (server.persistUserOnPost) server.persisted.push(persistedUser(clientMessageId))
      return { turn_ref: 'turn_1' }
    }
    return {}
  })
}

/** 服务端为停止的那一轮落账的未完成回复。时间戳缺省取未来 60 秒（保证晚于本地占位气泡）；
 *  offsetMs 相对「现在」，负值 = 比本地占位气泡还早（客户端时钟比服务端快）。 */
function incompleteReply(offsetMs = 60_000): Record<string, unknown> {
  return {
    event_id: 'evt_x', ts: new Date(Date.now() + offsetMs).toISOString(), role: 'assistant',
    content: '刚才说到一半', session_id: 'sess_1', incomplete: true,
  }
}

/** 服务端落账的用户消息：带本地发送时的幂等键（/history 的 client_message_id）。 */
function persistedUser(clientMessageId: string): Record<string, unknown> {
  return {
    event_id: 'evt_u', ts: new Date(Date.now() - 10_000).toISOString(), role: 'user',
    content: '继续讲讲', session_id: 'sess_1', client_message_id: clientMessageId,
  }
}

function assistantMessages(host: HTMLElement): Element[] {
  return [...host.querySelectorAll('[data-testid="chat-message"].msg-ai')]
}

function badgeCount(host: HTMLElement): number {
  return host.querySelectorAll('[data-testid="incomplete-badge"]').length
}

/** 在输入框里输入并点「发送」（斜杠命令走 Enter，见 enterCommand）。 */
async function submit(host: HTMLElement, text: string): Promise<void> {
  const textarea = host.querySelector('textarea') as HTMLTextAreaElement
  textarea.value = text
  textarea.dispatchEvent(new Event('input'))
  await flush()
  const sendButton = [...host.querySelectorAll('button')].find((b) => b.textContent?.includes('发送'))
  sendButton?.dispatchEvent(new Event('click'))
  await settle()
}

/** 斜杠命令：输入框里敲命令再按 Enter（发送按钮不解析斜杠）。 */
async function enterCommand(host: HTMLElement, text: string): Promise<void> {
  const textarea = host.querySelector('textarea') as HTMLTextAreaElement
  textarea.value = text
  textarea.dispatchEvent(new Event('input'))
  await flush()
  textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
  await settle()
}

/** 发一条消息并流出两段增量：页面上有一个流式占位气泡（无 eventId）。 */
async function sendAndStream(host: HTMLElement): Promise<void> {
  await submit(host, '继续讲讲')
  streamHandlers.current?.onDelta?.('刚才说')
  await flush()
  streamHandlers.current?.onDelta?.('到一半')
  await flush()
  expect(host.textContent).toContain('刚才说到一半')
}

/** 服务端推 run_state：用户点了停止（cancelled）或流中断（failed）。 */
function stopTurn(state: 'cancelled' | 'failed' = 'cancelled'): void {
  streamHandlers.current?.onRunState?.({ state, sessionId: 'sess_1', turnRef: 'turn_1' })
}

/** 回前台触发的又一次历史快照（先越过 1.5s 的节流窗口）。 */
async function laterRefresh(): Promise<void> {
  clockSkew += 2000
  document.dispatchEvent(new Event('visibilitychange'))
  await settle()
}

/** 放行所有被挂起的在飞请求（它们带着发出那一刻的旧快照落地）。 */
async function releaseHeld(): Promise<void> {
  for (const release of server.held.splice(0)) release()
  await settle()
}

beforeEach(() => {
  mocks.apiRequest.mockReset()
  uploadCallbacks.voice = null
  uploadCallbacks.image = null
})

afterEach(() => {
  routeState.query = {}
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('ChatView 未完成回复标记', () => {
  it('历史中 incomplete:true 的 assistant 消息显示「未完成」标记', async () => {
    mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('history?')) {
        return {
          messages: [
            {
              event_id: 'evt_a', ts: '2026-01-01T10:00:00+08:00', role: 'user',
              content: '你好', session_id: 'sess_1',
            },
            {
              event_id: 'evt_b', ts: '2026-01-01T10:00:05+08:00', role: 'assistant',
              content: '说到一半', session_id: 'sess_1', incomplete: true,
            },
          ],
          has_more: false, oldest_ts: '2026-01-01T10:00:00+08:00', oldest_id: 'evt_a',
        }
      }
      if (path === 'knowledge/libraries') return { libraries: [] }
      return {}
    })

    const host = mount()
    await flush()

    const badges = host.querySelectorAll('[data-testid="incomplete-badge"]')
    expect(badges).toHaveLength(1)
    expect(host.textContent).toContain('说到一半')
  })
})

/**
 * 对账只认权威结果：占位气泡只在两种情况下离开「待对账」——
 * 成功快照里有这一轮落账的回复（原地升级），或在停止之后才发出的成功快照里
 * 仍没有（确认没有落账回复，收口为普通气泡）。失败、被跳过、停止之前就在飞的
 * 请求都不算，占位气泡保持可被之后任一次快照原地升级，且不再显示流式光标。
 */
describe('ChatView 停止/中断后的对账', () => {
  beforeEach(() => {
    installHistoryServer()
  })

  it('停止触发的对账请求失败：不提前收口，之后的成功快照把占位气泡原地升级（一个气泡、有标记、不丢字）', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.persisted = [incompleteReply()]
    server.modes.push('fail')
    stopTurn()
    await settle()

    // 失败的对账不算权威结果：文字还在、没有流式光标，也还没有标记
    expect(assistantMessages(host)).toHaveLength(1)
    expect(host.textContent).toContain('刚才说到一半')
    expect(host.querySelector('.stream-caret')).toBeNull()
    expect(badgeCount(host)).toBe(0)

    await laterRefresh()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(1)
  })

  it('停止时已有一次快照请求在飞（通用刷新）：它的旧快照不收口占位气泡，在飞请求结束后的对账把它原地升级', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)

    // 回前台的快照请求先发出并挂起（此时服务端还没有这一轮的回复）
    server.modes.push('hold')
    await laterRefresh()
    expect(server.held).toHaveLength(1)

    server.persisted = [incompleteReply()]
    stopTurn()
    await settle()
    expect(assistantMessages(host)).toHaveLength(1)
    expect(badgeCount(host)).toBe(0)

    await releaseHeld()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(1)
    expect(host.querySelector('.stream-caret')).toBeNull()
  })

  it('run_state 之后紧跟的 done 帧不影响对账：在飞的权威快照落地时仍原地升级占位气泡', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.persisted = [incompleteReply()]
    server.modes.push('hold')
    stopTurn()
    await settle()
    // 真实帧序：内核先落账并推 run_state，渠道冲刷随后发 done；此时对账请求仍在飞
    streamHandlers.current?.onDone?.()
    await flush()
    await releaseHeld()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(1)
  })

  it('停止之后发出的成功快照里仍没有回复：确认这一轮没有落账，气泡收口为普通气泡，没有标记也没有光标', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)

    stopTurn('failed')
    await settle()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(0)
    expect(host.querySelector('.stream-caret')).toBeNull()
  })

  // ── 后面某一轮模型调用失败、前面几轮已展示过文字：服务端把已展示的文字按未完成回复落账，
  //    紧接着落一条失败提示（消息视图带 execution_failed:true；没有任何流式帧带提示的文字，
  //    它只会来自快照）。全局时间线窗只认领占位气泡，提示也必须随认领出现；
  //    第一轮就失败时没有未完成回复、只落提示，同样认领占位气泡 ──

  /** 服务端落账的失败提示：紧跟在未完成回复之后（时间戳晚于它），带 execution_failed 键。 */
  function failureNotice(): Record<string, unknown> {
    return {
      event_id: 'evt_f', ts: new Date(Date.now() + 61_000).toISOString(), role: 'assistant',
      content: '【系统提示】模型调用失败，请稍后重试。', session_id: 'sess_1',
      execution_failed: true,
    }
  }

  it('后面一轮模型调用失败（run_state failed）：未完成回复就地升级并带标记，失败提示紧跟在它后面，共两个气泡', async () => {
    server.persistUserOnPost = true
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.persisted.push(incompleteReply(), failureNotice())
    stopTurn('failed')
    await settle()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(2)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(bubbles[0].querySelector('[data-testid="incomplete-badge"]')).not.toBeNull()
    expect(bubbles[1].textContent).toContain('模型调用失败')
    expect(bubbles[1].querySelector('[data-testid="incomplete-badge"]')).toBeNull()
    expect(host.querySelector('.stream-caret')).toBeNull()
    expect(host.querySelectorAll('[data-testid="chat-message"].msg-user')).toHaveLength(1)
  })

  it('第一轮就失败（服务端只落失败提示，没有未完成回复）：提示认领占位气泡，只有一个气泡', async () => {
    server.persistUserOnPost = true
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.persisted.push(failureNotice())
    stopTurn('failed')
    await settle()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('模型调用失败')
    expect(bubbles[0].textContent).not.toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(0)
  })

  // ── run_state 帧随断线丢失（WS 重连不重放）：本地气泡一直标着流式，没有待对账标记。回前台的
  //    通用刷新合并全局快照，认领的是仍在流式的占位气泡；它后面的失败提示要随认领就位，
  //    不能被追加到末尾、排在之后本地发出的消息后面。（全局时间线窗此时不取快照，不在这里测。）──

  /** 窗里全部气泡，按显示顺序：[角色, 文字]。 */
  function bubbleOrder(host: HTMLElement): Array<[string, string]> {
    return [...host.querySelectorAll('[data-testid="chat-message"]')].map((bubble) => [
      bubble.classList.contains('msg-user') ? 'user' : 'ai',
      bubble.textContent ?? '',
    ])
  }

  function expectBubbles(host: HTMLElement, expected: Array<[string, string]>): void {
    const actual = bubbleOrder(host)
    expect(actual.map(([role]) => role)).toEqual(expected.map(([role]) => role))
    expected.forEach(([, text], index) => expect(actual[index][1]).toContain(text))
  }

  // 这一条守认领本身（流式占位气泡原地升级、不复制）与失败提示的位置、不重复。窗里没有别的本地
  // 消息时，「随认领就位」和「追加到末尾」的结果相同，分得出两者的是下一条
  it('run_state 丢失、回前台刷新：流式占位气泡原地升级为未完成回复，失败提示紧跟其后', async () => {
    server.persistUserOnPost = true
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.persisted.push(incompleteReply(), failureNotice())
    await laterRefresh() // 没有 stopTurn：run_state 帧丢了，气泡一直标着流式

    expectBubbles(host, [['user', '继续讲讲'], ['ai', '刚才说到一半'], ['ai', '模型调用失败']])
    expect(assistantMessages(host)[0].querySelector('[data-testid="incomplete-badge"]')).not.toBeNull()
    expect(host.querySelector('.stream-caret')).toBeNull()
  })

  it('run_state 丢失期间用户又用 Enter 发了第二条：失败提示仍紧跟未完成回复，第二条留在最后', async () => {
    server.persistUserOnPost = true
    const host = mount()
    await flush()
    await sendAndStream(host)

    // 运行中发送按钮是禁用的，Enter 仍能发出（enterCommand 就是「输入再按 Enter」）；第二条还在
    // 服务端队列里，快照里没有它。失败提示若不随认领就位而被追加到末尾，就会排到第二条后面
    server.persistUserOnPost = false
    await enterCommand(host, '再试一次')
    server.persisted.push(incompleteReply(), failureNotice())
    await laterRefresh()

    expectBubbles(host, [['user', '继续讲讲'], ['ai', '刚才说到一半'], ['ai', '模型调用失败'], ['user', '再试一次']])
  })

  // ── 位置配对：占位气泡认领「本轮用户消息之后的第一条回复」，不依赖客户端与服务端时钟一致。
  //    占位气泡的时间戳是客户端本地时间（取整到秒），落账回复的时间戳是服务端时间 ──

  const REPLY_STAMPS: Array<[string, number]> = [
    ['比占位气泡早 5 秒（客户端时钟偏快）', -5000],
    ['比占位气泡晚 3 秒', 3000],
  ]
  it.each(REPLY_STAMPS)('停止后按位置对账：落账回复%s，也原地升级为一个带标记的气泡', async (_when, offsetMs) => {
    server.persistUserOnPost = true
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.persisted.push(incompleteReply(offsetMs))
    stopTurn()
    await settle()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(1)
    expect(host.querySelector('.stream-caret')).toBeNull()
    expect(host.querySelectorAll('[data-testid="chat-message"].msg-user')).toHaveLength(1)
  })

  it('停止时用户乐观条还没升级（用户消息与回复一起落账），回复比占位气泡早几秒也按位置对账', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.persisted = [persistedUser(server.clientMessageIds[0]), incompleteReply(-5000)]
    stopTurn()
    await settle()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(1)
    expect(host.querySelectorAll('[data-testid="chat-message"].msg-user')).toHaveLength(1)
  })

  it('占位气泡原地升级时保留流式期间收到的工具调用卡与知识引用', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)
    // 工具卡只来自 tool_result 资产帧（服务端不推工具开始帧）
    streamHandlers.current?.onToolResult?.({
      callId: 'call_1',
      toolName: 'recall',
      assets: ['ast_0123456789abcdef0123456789abcdef'],
    })
    streamHandlers.current?.onCitations?.([{
      source: 'knowledge', source_type: '知识库-个人资料',
      filename: 'notes.md', location: '第 1 段',
    }])
    await flush()
    expect(host.querySelectorAll('.tool-call-card')).toHaveLength(1)
    expect(host.querySelectorAll('[data-testid="citation-item"]')).toHaveLength(1)

    server.persisted = [incompleteReply()]
    stopTurn()
    await settle()

    // 升级后的条目来自 /history（没有这两样），它们是占位气泡上本地才有的
    expect(assistantMessages(host)).toHaveLength(1)
    expect(badgeCount(host)).toBe(1)
    expect(host.querySelectorAll('.tool-call-card')).toHaveLength(1)
    expect(host.querySelectorAll('[data-testid="citation-item"]')).toHaveLength(1)
  })

  it('正常完成（run_state completed）的路径不变：不触发对账请求，气泡不会被之后无关的消息顶替', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)
    const callsBefore = server.calls

    streamHandlers.current?.onRunState?.({ state: 'completed', sessionId: 'sess_1', turnRef: 'turn_1' })
    streamHandlers.current?.onDone?.()
    await settle()

    expect(server.calls).toBe(callsBefore)
    expect(host.querySelector('.stream-caret')).toBeNull()

    server.persisted = [{
      event_id: 'evt_other', ts: new Date(Date.now() + 60_000).toISOString(), role: 'assistant',
      content: '一条新的主动消息', session_id: 'sess_1',
    }]
    await laterRefresh()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(2)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(0)
  })

  it('对账失败后，下一次成功快照确认没有落账回复：同样收口，之后无关的消息追加为新气泡而不顶替它', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.modes.push('fail')
    stopTurn()
    await settle()
    expect(assistantMessages(host)).toHaveLength(1)

    await laterRefresh() // 成功且为空：这一轮确实没有落账回复

    server.persisted = [{
      event_id: 'evt_other', ts: new Date(Date.now() + 60_000).toISOString(), role: 'assistant',
      content: '一条新的主动消息', session_id: 'sess_1',
    }]
    await laterRefresh()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(2)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(bubbles[1].textContent).toContain('一条新的主动消息')
  })

  it('形状不对的 200 响应不是权威快照：不收口占位气泡，之后的成功快照仍能原地升级', async () => {
    const host = mount()
    await flush()
    await sendAndStream(host)

    server.persisted = [incompleteReply()]
    server.modes.push('junk')
    stopTurn()
    await settle()
    expect(assistantMessages(host)).toHaveLength(1)
    expect(badgeCount(host)).toBe(0)

    await laterRefresh()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('刚才说到一半')
    expect(badgeCount(host)).toBe(1)
  })

  it('正常完成的回复不会被之后的刷新或下一次发送重复（快照按 event_id 合并）', async () => {
    server.persistUserOnPost = true
    const host = mount()
    await flush()
    await sendAndStream(host)
    streamHandlers.current?.onRunState?.({ state: 'completed', sessionId: 'sess_1', turnRef: 'turn_1' })
    streamHandlers.current?.onDone?.()
    await settle()
    // 服务端已落账这一轮的完整回复；本地气泡是流式拼出来的，没有 eventId
    server.persisted.push({
      event_id: 'evt_done', ts: new Date(Date.now() + 60_000).toISOString(), role: 'assistant',
      content: '刚才说到一半', session_id: 'timeline',
    })

    await laterRefresh() // 回前台
    const textarea = host.querySelector('textarea') as HTMLTextAreaElement
    textarea.value = '再问一句'
    textarea.dispatchEvent(new Event('input'))
    await flush()
    clockSkew += 2000
    const sendButton = [...host.querySelectorAll('button')].find((b) => b.textContent?.includes('发送'))
    sendButton?.dispatchEvent(new Event('click')) // 发送落定会触发一次通用刷新
    await settle()

    expect(assistantMessages(host)).toHaveLength(1)
    expect(host.textContent).toContain('刚才说到一半')
  })

  it('刷新只合并比当前窗口最新已落账条目更新的消息：不把更早的历史追加到窗底', async () => {
    server.persistUserOnPost = true
    const host = mount()
    await flush()
    // 窗口先有一页已落账历史（最新一条 evt_now 为当前窗口锚点）
    server.persisted = [{
      event_id: 'evt_now', ts: new Date(Date.now() - 1_000).toISOString(), role: 'assistant',
      content: '窗口里已有的消息', session_id: 'timeline',
    }]
    await laterRefresh()
    expect(host.textContent).toContain('窗口里已有的消息')

    server.persisted = [
      {
        event_id: 'evt_old_u', ts: '2020-01-01T00:00:00Z', role: 'user',
        content: '很久以前的提问', session_id: 'ses_old',
      },
      {
        event_id: 'evt_old_a', ts: '2020-01-01T00:00:05Z', role: 'assistant',
        content: '很久以前的回答', session_id: 'ses_old',
      },
      ...server.persisted,
      incompleteReply(),
    ]
    stopTurn()
    await settle()

    const bubbles = assistantMessages(host)
    expect(bubbles.some((b) => b.textContent?.includes('刚才说到一半'))).toBe(true)
    expect(badgeCount(host)).toBe(1)
    expect(host.textContent).not.toContain('很久以前')
  })

  // ── UI2 单窗口连续流：没有会话分组/会话编号/新建对话入口 ──

  it('单窗口连续消息流：不渲染会话分组、会话条与新建对话入口', async () => {
    const timeline = [
      {
        event_id: 'evt_a', ts: '2026-01-01T10:00:05+08:00', role: 'assistant',
        content: '历史第二条', session_id: 'sess_2',
      },
      {
        event_id: 'evt_u', ts: '2026-01-01T10:00:00+08:00', role: 'user',
        content: '历史第一条', session_id: 'sess_1',
      },
    ]
    mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('history/voice')) return { messages: {} }
      return { messages: timeline, has_more: false, next_before: null, total: 2 }
    })
    const host = mount()
    await settle()

    expect(host.querySelectorAll('[data-testid="chat-message"]')).toHaveLength(2)
    expect(host.querySelector('.session-block-head'), '不应再有会话块头').toBeNull()
    expect(host.querySelector('.chat-topbar'), '不应再有会话条').toBeNull()
    expect(host.querySelector('.chat-token-bar'), '不应再有底部会话信息条').toBeNull()
    expect(host.textContent).not.toContain('新建对话')

    // /new 已随「新建对话入口」一起退场：走未知命令提示，不再换会话
    await enterCommand(host, '/new')
    expect(host.textContent).toContain('未知命令：/new')
  })
})

/**
 * UI2 消息查找跳转：`/?anchor=<event_id>` 进入对话页 → 以锚点为页最新端拉一页，
 * 整窗替换为该页并短暂高亮目标消息；「回到最新」清掉锚点参数重拉首页。
 */
describe('ChatView 消息查找跳转', () => {
  function isolateJumpServer(): void {
    mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.includes('anchor=')) {
        return {
          messages: [
            {
              event_id: 'evt_c', ts: '2026-01-02T10:00:00+08:00', role: 'assistant',
              content: '更新的消息', session_id: 'sess_2',
            },
            {
              event_id: 'evt_b', ts: '2026-01-01T10:00:00+08:00', role: 'user',
              content: '目标消息', session_id: 'sess_1',
            },
          ],
          has_more: false,
          next_before: null,
          total: 9,
        }
      }
      if (path.startsWith('history/voice')) return { messages: {} }
      return { messages: [], has_more: false, next_before: null, total: 9 }
    })
  }

  it('带 anchor 参数进入：窗口替换为锚点页并短暂高亮目标消息', async () => {
    isolateJumpServer()
    routeState.query = { anchor: 'evt_b' }
    const host = mount()
    await settle()

    expect(host.textContent).toContain('目标消息')
    const flashed = host.querySelector('.msg-flash')
    expect(flashed, '目标消息应短暂高亮').not.toBeNull()
    expect(flashed?.getAttribute('data-event-id')).toBe('evt_b')
    // 跳转看的是旧消息：浮钮显形且文案是「回到最新」
    const floater = [...host.querySelectorAll('.scroll-bottom-btn')].pop()
    expect(floater?.textContent ?? '').toContain('回到最新')

    // 回归（P2-2）：锚点页往往正好落在页底，滚动事件会把 following 置回 true；
    // 此时浮钮必须仍然在（canReturnLatest 独立于 following）
    const scroller = host.querySelector('.chat-messages') as HTMLElement
    scroller.dispatchEvent(new Event('scroll'))
    await settle()
    expect(host.querySelectorAll('.scroll-bottom-btn'), '贴底也必须保留「回到最新」').toHaveLength(1)
  })

  it('从跳转页直接发送：先回最新再发，时间线中段不留缺口', async () => {
    const paths: string[] = []
    mocks.apiRequest.mockImplementation(async (method: string, path: string) => {
      paths.push(path)
      if (path.includes('anchor=')) {
        return {
          messages: [{
            event_id: 'evt_b', ts: '2026-01-01T10:00:00+08:00', role: 'user',
            content: '很久以前的一条', session_id: 'sess_1',
          }],
          has_more: false,
          next_before: null,
          total: 5,
          has_newer: true,
        }
      }
      if (path.startsWith('history/voice')) return { messages: {} }
      if (path.startsWith('history/search')) return { items: [], total: 0 }
      if (path.startsWith('history?limit=0')) return { messages: [], has_more: false, total: 5 }
      return {
        messages: [{
          event_id: 'evt_newest', ts: '2026-01-02T10:00:00+08:00', role: 'assistant',
          content: '最新的一条', session_id: 'sess_2',
        }],
        has_more: false,
        next_before: null,
        total: 5,
        has_newer: false,
      }
    })
    routeState.query = { anchor: 'evt_b' }
    const host = mount()
    await settle()
    expect(host.textContent).toContain('很久以前的一条')

    await submit(host, '从旧消息页发一条')
    await settle()

    // 发送前先补了「无锚点」的最新页（不是直接往旧页尾部追加）
    expect(host.textContent).toContain('最新的一条')
    expect(host.textContent).toContain('从旧消息页发一条')
    const newestRequests = paths.filter((path) => path.startsWith('history?limit=50'))
    expect(newestRequests.length).toBeGreaterThan(0)
    expect(newestRequests[newestRequests.length - 1]).not.toContain('anchor=')
  })

  it('跳转失败时退回最新页，不把窗口留空', async () => {
    mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.includes('anchor=')) throw new Error('anchor 不存在')
      if (path.startsWith('history/voice')) return { messages: {} }
      return {
        messages: [{
          event_id: 'evt_new', ts: '2026-01-03T10:00:00+08:00', role: 'assistant',
          content: '最新一条', session_id: 'sess_1',
        }],
        has_more: false,
        next_before: null,
        total: 1,
      }
    })
    routeState.query = { anchor: 'evt_gone' }
    const host = mount()
    await settle()

    expect(host.textContent).toContain('无法定位这条消息')
    expect(host.textContent).toContain('最新一条')
  })
})

/**
 * 单时间线发送：直接 POST /chat（不带 session_id、不先建会话）；
 * 发送失败时消息不丢，用户看到失败提示并可在原消息上重试。
 */
describe('ChatView 单时间线发送', () => {
  beforeEach(() => {
    installHistoryServer()
  })

  function chatPosts(): unknown[][] {
    return mocks.apiRequest.mock.calls.filter(([method, path]) => method === 'POST' && path === 'chat')
  }

  it('第一条消息直接 POST /chat：不携带 session_id', async () => {
    const host = mount()
    await flush()

    await submit(host, '你好')

    const posts = chatPosts()
    expect(posts, '应发出一次 POST /chat').toHaveLength(1)
    const body = posts[0][2] as Record<string, unknown>
    expect(body.text).toBe('你好')
    expect(typeof body.client_message_id).toBe('string')
    expect('session_id' in body).toBe(false)
  })

  it('发送失败：显示发送失败提示，消息不丢也不丢思考中状态', async () => {
    const original = mocks.apiRequest.getMockImplementation()
    mocks.apiRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      if (method === 'POST' && path === 'chat') throw new Error('服务暂时不可用')
      return original!(method, path, body)
    })
    const host = mount()
    await flush()

    await submit(host, '你好')

    const banner = host.querySelector('.error-banner[role="alert"]')
    expect(banner?.textContent ?? '', '应显示发送失败提示').toContain('服务暂时不可用')
    expect(chatPosts(), 'POST /chat 确实尝试过').toHaveLength(1)
    expect(host.querySelectorAll('[data-testid="chat-message"].msg-user'), '用户发的消息仍留在窗里').toHaveLength(1)
    expect(host.querySelector('.thinking-dots'), '发送失败后不应一直显示思考中').toBeNull()
  })

  it('发送失败可在原消息上重试：不新插气泡，重试沿用同一幂等键并清掉失败态', async () => {
    const original = mocks.apiRequest.getMockImplementation()
    let failNext = true
    mocks.apiRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      if (failNext && method === 'POST' && path === 'chat') {
        failNext = false
        throw new Error('网络不可用')
      }
      return original!(method, path, body)
    })
    const host = mount()
    await flush()

    await submit(host, '再试一次')
    const failedRow = host.querySelector('[data-testid="chat-message"].msg-user .msg-actions') as HTMLElement
    expect(failedRow.textContent).toContain('发送失败')
    const retry = failedRow.querySelector('[data-testid="msg-retry"]') as HTMLButtonElement
    expect(retry, '失败消息的操作行应给重试').not.toBeNull()
    expect(chatPosts(), '第一次发送失败').toHaveLength(1)

    retry.dispatchEvent(new Event('click'))
    await settle()

    // 原消息仍在原位（不多出一条），失败态清掉
    const bubbles = host.querySelectorAll('[data-testid="chat-message"].msg-user')
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('再试一次')
    expect(bubbles[0].textContent).not.toContain('发送失败')
    const posts = chatPosts()
    expect(posts, '重试应重新发一次').toHaveLength(2)
    // 重试沿用同一条消息的幂等键（服务端去重兜底），不会变成两条用户消息
    const ids = posts.map((post) => (post[2] as { client_message_id?: string }).client_message_id)
    expect(ids[1]).toBe(ids[0])
  })

  it('A10b 消息操作行：常显 HH:MM + 复制，悬停时间给完整日期，消息头不再重复时间', async () => {
    const hitTs = '2026-12-18T09:05:00+08:00'
    const d = new Date(hitTs)
    const p = (n: number): string => String(n).padStart(2, '0')
    const clock = `${p(d.getHours())}:${p(d.getMinutes())}`
    const fullDate = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${clock}`
    installHistoryServer()
    server.persisted.push({
      event_id: 'evt_u',
      ts: hitTs,
      role: 'user',
      content: '早',
      session_id: 'sess_1',
    })
    const host = mount()
    await settle()

    const row = host.querySelector('.msg-user .msg-actions') as HTMLElement
    expect(row, '每条消息下方应有固定操作行').not.toBeNull()
    expect(row.textContent).toContain(clock)
    expect(row.textContent).toContain('复制')

    const time = row.querySelector('.msg-time') as HTMLElement
    expect(time.getAttribute('title')).toBe(fullDate)

    const name = host.querySelector('.msg-user .msg-name') as HTMLElement
    expect(name.textContent, '时间只出现在操作行，不在消息头重复').not.toContain(clock)
  })
})

describe('ChatView 上传、他端回合与锚点刷新', () => {
  beforeEach(() => {
    installHistoryServer()
  })

  it('图片与整段语音上传：本地条目带响应 event_id，随后刷新快照不产生重复', async () => {
    const host = mount()
    await flush()
    const audioTs = new Date(Date.now() + 60_000).toISOString()
    const imageTs = new Date(Date.now() + 61_000).toISOString()
    server.persisted = [
      { event_id: 'evt_audio', ts: audioTs, role: 'user', content: '语音转写', session_id: 'timeline' },
      { event_id: 'evt_image', ts: imageTs, role: 'user', content: '图片描述', session_id: 'timeline', assets: ['ast_img'], asset_kind: 'image' },
    ]
    const callsBefore = server.calls

    uploadCallbacks.voice?.onTranscribed?.('语音转写', 'evt_audio')
    uploadCallbacks.image?.onAccepted?.('图片描述', 'ast_img', 'evt_image')
    await settle()
    await settle()

    expect(server.calls, '上传后应刷新历史快照').toBeGreaterThan(callsBefore)
    const users = host.querySelectorAll('[data-testid="chat-message"].msg-user')
    expect(users).toHaveLength(2)
    expect(host.textContent).toContain('语音转写')
    expect(host.textContent).toContain('图片描述')
  })

  it('他端文本回合：首个 delta 拉快照补用户消息并进入运行态，可按 turn_ref 停止', async () => {
    const host = mount()
    await flush()
    server.persisted = [{
      event_id: 'evt_remote_u', ts: new Date(Date.now() - 10_000).toISOString(),
      role: 'user', content: '他端的提问', session_id: 'timeline',
    }]
    const callsBefore = server.calls

    streamHandlers.current?.onDelta?.('他端的回答')
    await settle()
    await settle()

    expect(server.calls, '他端回合首个 delta 应触发快照刷新').toBeGreaterThan(callsBefore)
    expect(host.textContent).toContain('他端的提问')
    expect(host.textContent).toContain('他端的回答')
    const stop = host.querySelector('[data-testid="chat-stop"]') as HTMLButtonElement | null
    expect(stop, '他端回合运行中应显示停止按钮').not.toBeNull()
    stop?.click()
    await settle()
    const stopCall = mocks.apiRequest.mock.calls.find(
      ([method, path]) => method === 'POST' && path === 'chat/stop',
    )
    expect(stopCall?.[2]).toEqual({ turn_ref: 'evt_remote_u' })
  })

  it('他端回合首帧后快照未到就点停止：先等快照落定再带 turn_ref 停止', async () => {
    const host = mount()
    await flush()
    server.persisted = [{
      event_id: 'evt_remote_u', ts: new Date(Date.now() - 10_000).toISOString(),
      role: 'user', content: '他端的提问', session_id: 'timeline',
    }]
    server.modes.push('hold')

    streamHandlers.current?.onDelta?.('他端的回答')
    await flush()
    const stop = host.querySelector('[data-testid="chat-stop"]') as HTMLButtonElement | null
    expect(stop).not.toBeNull()
    stop?.click()
    await flush()
    // 快照还在飞：暂不发送 stop（没有可用的 turn_ref）
    expect(mocks.apiRequest.mock.calls.some(
      ([method, path]) => method === 'POST' && path === 'chat/stop',
    )).toBe(false)

    await releaseHeld()
    await settle()
    await settle()
    const stopCall = mocks.apiRequest.mock.calls.find(
      ([method, path]) => method === 'POST' && path === 'chat/stop',
    )
    expect(stopCall?.[2]).toEqual({ turn_ref: 'evt_remote_u' })
  })

  it('他端回合完成时本地流式回复按快照位置认领，不重复气泡', async () => {
    const host = mount()
    await flush()
    server.persisted = [{
      event_id: 'evt_remote_u', ts: new Date(Date.now() - 10_000).toISOString(),
      role: 'user', content: '他端的提问', session_id: 'timeline',
    }]

    streamHandlers.current?.onDelta?.('完整回答')
    await settle()
    streamHandlers.current?.onRunState?.({ state: 'completed', sessionId: 'timeline', turnRef: 'evt_remote_u' })
    streamHandlers.current?.onDone?.()
    await settle()
    // 服务端回复时间戳故意早于本地气泡：只能按快照位置认领（时钟偏差不收口）
    server.persisted.push({
      event_id: 'evt_remote_a', ts: new Date(Date.now() - 5_000).toISOString(),
      role: 'assistant', content: '完整回答', session_id: 'timeline',
    })
    await laterRefresh()

    const bubbles = assistantMessages(host)
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].textContent).toContain('完整回答')
  })

  it('锚点旧页：回前台快照与实时 delta 不追加到旧页尾部，只提示有新消息', async () => {
    mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.includes('anchor=')) {
        return {
          messages: [{
            event_id: 'evt_b', ts: '2026-01-01T10:00:00+08:00', role: 'user',
            content: '旧页目标消息', session_id: 'ses_1',
          }],
          has_more: false, next_before: null, total: 3, has_newer: true,
        }
      }
      if (path.startsWith('history/voice')) return { messages: {} }
      if (path.includes('limit=200')) {
        return {
          messages: [{
            event_id: 'evt_new', ts: '2026-01-03T10:00:00+08:00', role: 'assistant',
            content: '最新快照消息', session_id: 'timeline',
          }],
          has_more: false, next_before: null, total: 3, has_newer: false,
        }
      }
      if (path.startsWith('history?limit=0')) return { messages: [], has_more: false, total: 3 }
      return {
        messages: [{
          event_id: 'evt_new', ts: '2026-01-03T10:00:00+08:00', role: 'assistant',
          content: '最新快照消息', session_id: 'timeline',
        }],
        has_more: false, next_before: null, total: 3, has_newer: false,
      }
    })
    routeState.query = { anchor: 'evt_b' }
    const host = mount()
    await settle()
    expect(host.textContent).toContain('旧页目标消息')

    // 回前台触发通用快照刷新：最新消息不能拼到旧页尾部
    document.dispatchEvent(new Event('visibilitychange'))
    await settle()
    expect(host.textContent).not.toContain('最新快照消息')
    expect(host.textContent).toContain('旧页目标消息')

    // 实时 delta 同样不追加到旧页
    streamHandlers.current?.onDelta?.('实时新回答')
    await flush()
    expect(host.textContent).not.toContain('实时新回答')

    const floater = [...host.querySelectorAll('.scroll-bottom-btn')].pop()
    expect(floater?.textContent ?? '').toContain('回到最新')
  })
})

describe('ChatView 普通上滑翻页不是锚点旧页', () => {
  it('普通上滑后实时 delta 与语音/图片上传正常显示，浮钮仍是回到底部', async () => {
    const newest = [
      { event_id: 'evt_new2', ts: '2026-01-02T10:02:00+08:00', role: 'assistant', content: '最新回答', session_id: 'timeline' },
      { event_id: 'evt_new1', ts: '2026-01-02T10:01:00+08:00', role: 'user', content: '最新提问', session_id: 'timeline' },
    ]
    const older = [
      { event_id: 'evt_old2', ts: '2026-01-02T10:00:00+08:00', role: 'assistant', content: '较早回答', session_id: 'timeline' },
      { event_id: 'evt_old1', ts: '2026-01-02T09:59:00+08:00', role: 'user', content: '较早提问', session_id: 'timeline' },
    ]
    mocks.apiRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
      if (path.startsWith('history/voice')) return { messages: {} }
      if (path.startsWith('history?limit=0')) return { messages: [], has_more: false, total: 4 }
      if (path.includes('before=')) {
        return { messages: older, has_more: false, next_before: null, total: 4, has_newer: true }
      }
      if (path.startsWith('history?limit=200')) {
        return { messages: [], has_more: false, next_before: null, total: 4, has_newer: false }
      }
      if (path.startsWith('history?limit=50')) {
        return { messages: newest, has_more: true, next_before: 'cursor-old', total: 4, has_newer: false }
      }
      if (method === 'POST' && path === 'chat') return { turn_ref: 'turn_1' }
      if (path === 'knowledge/libraries') return { libraries: [] }
      return {}
    })
    const host = mount()
    await settle()
    expect(host.textContent).toContain('最新回答')

    const scroller = host.querySelector('.chat-messages') as HTMLElement
    scroller.scrollTop = 0
    scroller.dispatchEvent(new Event('scroll'))
    await settle()
    await settle()
    expect(host.textContent).toContain('较早回答')

    // 暂停跟随（非锚点态）：浮钮文案必须是回到底部而不是回到最新
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 1000 })
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 500 })
    scroller.scrollTop = 100
    scroller.dispatchEvent(new Event('scroll'))
    await flush()
    const floater = host.querySelector('.scroll-bottom-btn')
    expect(floater?.textContent ?? '').toContain('回到底部')
    expect(floater?.textContent ?? '').not.toContain('回到最新')

    // 他端实时 delta 正常上屏，不被当成锚点旧页吞掉
    streamHandlers.current?.onDelta?.('实时回答')
    await flush()
    expect(host.textContent).toContain('实时回答')
    const floaterAfterDelta = host.querySelector('.scroll-bottom-btn')
    expect(floaterAfterDelta?.textContent ?? '').toContain('回到底部')

    // 本端语音/图片上传正常显示（不落进旧页断档，也不被吞掉）
    await uploadCallbacks.voice?.onTranscribed?.('语音提问', 'evt_voice')
    await flush()
    expect(host.textContent).toContain('语音提问')
    await uploadCallbacks.image?.onAccepted?.('图片描述', 'ast_img', 'evt_img')
    await flush()
    expect(host.textContent).toContain('图片描述')
    expect(host.querySelectorAll('[data-testid="chat-message"].msg-user').length).toBeGreaterThanOrEqual(4)
  })
})
