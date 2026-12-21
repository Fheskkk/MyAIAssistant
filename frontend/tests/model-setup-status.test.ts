import { createApp, h, nextTick } from 'vue'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 桌面端「模型未配置」提示（GET /config/setup-status 契约消费面）：
 * 1. ready=false → 聊天页顶部提示条；缺对话模型禁用发送，缺向量模型只警告；
 * 2. 配置修好后回到聊天页（重新挂载）→ ready=true 提示立即收起；
 * 3. 缺配置期间低频轮询，ready 后停止；
 * 4. POST /chat 503 model_not_configured → 同一条提示，不冒充网络错误、不自动重试、不重复插用户消息；
 * 5. ready=null / 状态接口失败 → 不阻塞、不禁用聊天（旧服务端兼容）；
 * 6. 窄窗（940）结构约束：正常文档流 + 行内换行，不遮挡输入框与消息。
 *
 * 只打桩 WS/语音/路由等重依赖；状态与发送走真实 apiRequest 替身。
 */

const mocks = vi.hoisted(() => ({
  apiRequest: vi.fn(),
  createSession: vi.fn(async () => 'sess_1'),
  push: vi.fn(),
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
  useRouter: () => ({ push: mocks.push, replace: vi.fn() }),
}))

vi.mock('../src/ws/stream', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/ws/stream')>()
  return {
    ...actual,
    StreamConnection: class {
      session: string
      constructor(session: string) {
        this.session = session
      }
      connect(): void {}
      dispose(): void {}
      sendText(): void {}
    },
  }
})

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
import {
  SETUP_POLL_INTERVAL_MS,
  __resetSetupStatusForTests,
  startSetupStatusWatch,
} from '../src/stores/setupStatus'
import { missingRoles, parseSetupStatus } from '../src/api/setupStatus'
import {
  __resetConnectionProfilesForTests,
  ensureConnectionProfiles,
} from '../src/stores/connection'
import { writeActiveProfileId, writeStoredProfiles } from '../src/api/base'

let mounted: ReturnType<typeof createApp> | null = null

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(ChatView)
  // 路由被整体打桩：router-link 给空桩
  mounted.component('router-link', { render() { return h('a') } })
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  await nextTick()
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
  await nextTick()
}

async function settle(): Promise<void> {
  await flush()
  await new Promise<void>((resolve) => setTimeout(resolve, 0))
  await flush()
}

// ── 契约应答脚手架 ──

interface MissingItem {
  role: string
  label?: string
  required?: boolean
  optional?: boolean
  state?: string
  code?: string
  reason?: string
}

/** ready=false 的标准应答（schema_version=1）。 */
function setupPayload(missing: MissingItem[], ready: boolean | null = false): Record<string, unknown> {
  return {
    schema_version: 1,
    ready,
    summary: ready === false ? '还有用途没有绑定模型' : '',
    required_missing: missing.filter((item) => item.required).map((item) => item.role),
    missing: missing.map((item) => ({
      role: item.role,
      label: item.label ?? item.role,
      required: item.required ?? true,
      optional: item.optional ?? false,
      state: item.state ?? 'unbound',
      code: item.code ?? '',
      reason: item.reason ?? '',
      provider: item.provider ?? '',
      model: item.model ?? '',
      fix: item.fix ?? '',
    })),
    items: Object.fromEntries(missing.map((item) => [item.role, { role: item.role, state: 'unbound' }])),
    config: { roles: { chat: 'secret-provider-key-leak' } },
    checked_at: '2026-12-20T10:00:00+08:00',
  }
}

const state = {
  setup: null as unknown,
  setupError: null as Error | null,
  chatError: null as Error | null,
  chatPosts: [] as unknown[],
  setupCalls: 0,
}

function installServer(): void {
  state.setup = setupPayload([])
  state.setupError = null
  state.chatError = null
  state.chatPosts = []
  state.setupCalls = 0
  mocks.apiRequest.mockImplementation(async (method: string, path: string, body?: unknown) => {
    if (path === 'config/setup-status') {
      state.setupCalls += 1
      if (state.setupError) throw state.setupError
      return state.setup
    }
    if (path.startsWith('history/voice')) return { messages: {} }
    if (path.startsWith('history/search')) return { items: [], total: 0 }
    if (path.startsWith('history')) {
      return { messages: [], has_more: false, next_before: null, oldest_ts: '', oldest_id: '', total: 0 }
    }
    if (path.startsWith('tasks')) return { tasks: [] }
    if (path === 'knowledge/libraries') return { libraries: [] }
    if (method === 'POST' && path === 'chat') {
      if (state.chatError) throw state.chatError
      state.chatPosts.push(body)
      return { session_id: 'sess_1', turn_ref: 'turn_1' }
    }
    return {}
  })
}

function installProfile(): void {
  writeStoredProfiles([{
    id: 'prf_test',
    name: '测试连接',
    base_url: 'http://assistant.test',
    server_id: 'srv_test',
    last_used: '2026-12-20T10:00:00+08:00',
    credential_ref: 'keyring://test/prf_test',
  }])
  writeActiveProfileId('prf_test')
}

function sendButton(host: HTMLElement): HTMLButtonElement {
  return host.querySelector('[data-testid="chat-send"]') as HTMLButtonElement
}

function banner(host: HTMLElement): HTMLElement | null {
  return host.querySelector('[data-testid="setup-status-banner"]')
}

async function typeAndSend(host: HTMLElement, text: string): Promise<void> {
  await fill(host, text)
  sendButton(host).dispatchEvent(new Event('click'))
  await settle()
}

/** 输入草稿（发送按钮还要求有文字才可用）。 */
async function fill(host: HTMLElement, text: string): Promise<void> {
  const textarea = host.querySelector('textarea') as HTMLTextAreaElement
  textarea.value = text
  textarea.dispatchEvent(new Event('input'))
  await flush()
}

function chatPostCount(): number {
  return mocks.apiRequest.mock.calls.filter(([method, path]) => method === 'POST' && path === 'chat').length
}

beforeEach(() => {
  mocks.apiRequest.mockReset()
  mocks.createSession.mockClear()
  mocks.push.mockClear()
  document.body.innerHTML = ''
  localStorage.clear()
  __resetSetupStatusForTests()
  __resetConnectionProfilesForTests()
  installServer()
  routeState.query = {}
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  localStorage.clear()
  __resetSetupStatusForTests()
  __resetConnectionProfilesForTests()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('契约解析（schema_version=1）', () => {
  it('保留 ready 三态与 required_missing/missing，丢弃 config（不留密钥线索）', () => {
    const parsed = parseSetupStatus(setupPayload([
      { role: 'chat', required: true, optional: false },
      { role: 'rerank', required: false, optional: true },
    ]))
    expect(parsed?.ready).toBe(false)
    expect(parsed?.requiredMissing).toEqual(['chat'])
    expect(missingRoles(parsed)).toEqual(['chat', 'rerank'])
    expect(parsed?.missing[1].optional).toBe(true)
    expect(JSON.stringify(parsed)).not.toContain('secret-provider-key-leak')
    expect(Object.keys(parsed ?? {})).not.toContain('config')
    expect(parseSetupStatus({ ...setupPayload([], null), ready: null })?.ready).toBeNull()
  })

  it('schema_version 不是 1 或响应不是对象 → null（按未知降级）', () => {
    expect(parseSetupStatus({ ...setupPayload([], true), schema_version: 2 })).toBeNull()
    expect(parseSetupStatus({ ready: false })).toBeNull()
    expect(parseSetupStatus('not-json')).toBeNull()
  })
})

describe('模型未配置提示条', () => {
  it('缺对话模型与向量模型：顶部提示条按 required_missing 列出，发送被禁用并说明原因', async () => {
    state.setup = setupPayload([
      { role: 'chat', label: '对话', required: true },
      { role: 'embedding', label: 'embedding', required: true },
      { role: 'vision', label: '识图', required: false, optional: true },
    ])
    const host = mount()
    await settle()

    const bannerEl = banner(host)
    expect(bannerEl, '应显示提示条').not.toBeNull()
    expect(bannerEl?.querySelector('.setup-headline')?.textContent?.trim())
      .toBe('还没有配置对话模型、向量模型')
    // 可选项默认折叠成一条摘要，不再同屏多行
    expect(bannerEl?.querySelector('[data-testid="setup-status-vision"]'), '可选识图默认不展开')
      .toBeNull()
    const summary = bannerEl?.querySelector('[data-testid="setup-optional-summary"]') as HTMLButtonElement
    expect(summary.textContent).toContain('另有 1 项可选能力未配置（识图）')
    expect(summary.getAttribute('aria-expanded')).toBe('false')
    expect(bannerEl?.querySelectorAll('.setup-row'), '默认只展示必需项').toHaveLength(2)
    summary.dispatchEvent(new Event('click'))
    await flush()
    expect(summary.getAttribute('aria-expanded')).toBe('true')
    expect(bannerEl?.querySelector('[data-testid="setup-status-vision"]')?.classList.contains('is-optional'))
      .toBe(true)
    expect(bannerEl?.querySelector('[data-testid="setup-status-chat"]')?.textContent)
      .toContain('暂时不能发送消息')
    expect(bannerEl?.querySelector('[data-testid="setup-status-embedding"]')?.textContent)
      .toContain('记忆和知识库暂不可用')

    // 点按钮 → 设置页对应用途配置（chat）
    const action = bannerEl?.querySelector('[data-testid="setup-action-chat"]') as HTMLButtonElement
    action.dispatchEvent(new Event('click'))
    await flush()
    expect(mocks.push).toHaveBeenCalledWith({
      path: '/settings/model',
      query: { panel: 'purposes', role: 'chat' },
    })
    expect(mocks.push).toHaveBeenCalledTimes(1)

    // 发送禁用 + 输入区说明（草稿不会被清空）
    const textarea = host.querySelector('textarea') as HTMLTextAreaElement
    textarea.value = '你好'
    textarea.dispatchEvent(new Event('input'))
    await flush()
    expect(sendButton(host).disabled, '缺对话模型时发送按钮禁用').toBe(true)
    expect(host.querySelector('[data-testid="chat-send-blocked"]')?.textContent)
      .toContain('先在设置中配置对话模型')

    // 回车也不发
    textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await settle()
    expect(chatPostCount(), '缺对话模型时不应发出 POST /chat').toBe(0)
    expect(host.querySelectorAll('[data-testid="chat-message"].msg-user')).toHaveLength(0)
    expect(textarea.value, '草稿保留').toBe('你好')

    // config.roles 里的密钥线索不展示
    expect(host.textContent).not.toContain('secret-provider-key-leak')
  })

  it('只缺向量模型：聊天仍可发送，提示只说明记忆/知识库不可用，不误报聊天不可用', async () => {
    state.setup = setupPayload([{ role: 'embedding', required: true }])
    const host = mount()
    await settle()

    const bannerEl = banner(host)
    expect(bannerEl, '应显示提示条').not.toBeNull()
    expect(bannerEl?.getAttribute('role'), '非阻断提示').toBe('status')
    expect(bannerEl?.textContent).toContain('记忆和知识库暂不可用')
    expect(bannerEl?.textContent).not.toContain('暂时不能发送消息')
    expect(bannerEl?.querySelector('[data-testid="setup-status-chat"]')).toBeNull()

    await fill(host, '还能聊吗')
    expect(sendButton(host).disabled).toBe(false)
    expect(host.querySelector('[data-testid="chat-send-blocked"]')).toBeNull()

    await typeAndSend(host, '还能聊吗')
    expect(chatPostCount(), '缺向量模型不拦发送').toBe(1)
    expect(host.querySelectorAll('[data-testid="chat-message"].msg-user')).toHaveLength(1)
  })

  it('只有可选项缺失：收起为摘要，展开后次级样式且不影响发送', async () => {
    state.setup = setupPayload([
      { role: 'vision', required: false, optional: true },
    ])
    const host = mount()
    await settle()

    const bannerEl = banner(host)
    expect(bannerEl?.querySelector('.setup-headline')?.textContent?.trim())
      .toBe('部分可选能力还没有配置')
    expect(bannerEl?.querySelector('[data-testid="setup-status-vision"]')).toBeNull()

    const summary = bannerEl?.querySelector('[data-testid="setup-optional-summary"]') as HTMLButtonElement
    expect(summary.textContent).toContain('另有 1 项可选能力未配置（识图）')
    summary.dispatchEvent(new Event('click'))
    await flush()

    const row = bannerEl?.querySelector('[data-testid="setup-status-vision"]')
    expect(row, '展开后可见识图').not.toBeNull()
    expect(row?.classList.contains('is-optional')).toBe(true)
    await fill(host, '识图先不管')
    expect(sendButton(host).disabled).toBe(false)
  })

  it('首次启动四项缺失：必需项两行 + 一条可选摘要，默认不同屏四行', async () => {
    state.setup = setupPayload([
      { role: 'chat', required: true },
      { role: 'embedding', required: true },
      { role: 'rerank', required: false, optional: true },
      { role: 'vision', required: false, optional: true },
    ])
    const host = mount()
    await settle()

    const bannerEl = banner(host) as HTMLElement
    expect(bannerEl.querySelectorAll('.setup-row'), '默认只有必需项两行').toHaveLength(2)
    expect(bannerEl.querySelector('[data-testid="setup-status-rerank"]')).toBeNull()
    expect(bannerEl.querySelector('[data-testid="setup-status-vision"]')).toBeNull()

    const summary = bannerEl.querySelector('[data-testid="setup-optional-summary"]') as HTMLButtonElement
    expect(summary.textContent).toContain('另有 2 项可选能力未配置（重排、识图）')
    expect(summary.getAttribute('aria-expanded')).toBe('false')

    // 展开后逐项可见，且各自的配置按钮仍可直达对应用途
    summary.dispatchEvent(new Event('click'))
    await flush()
    expect(bannerEl.querySelectorAll('.setup-row')).toHaveLength(4)
    expect(bannerEl.querySelector('[data-testid="setup-status-rerank"]')).not.toBeNull()
    const rerankAction = bannerEl.querySelector('[data-testid="setup-action-rerank"]') as HTMLButtonElement
    rerankAction.dispatchEvent(new Event('click'))
    await flush()
    expect(mocks.push).toHaveBeenCalledWith({
      path: '/settings/model',
      query: { panel: 'purposes', role: 'rerank' },
    })

    // 再次点击收起，回到两行
    summary.dispatchEvent(new Event('click'))
    await flush()
    expect(bannerEl.querySelectorAll('.setup-row')).toHaveLength(2)
    expect(summary.getAttribute('aria-expanded')).toBe('false')
  })

  it('唯一绑定的对话模型停用：提示条与输入区都给出具体停用原因并拦发送', async () => {
    state.setup = setupPayload([{
      role: 'chat',
      label: '对话模型',
      required: true,
      state: 'disabled',
      code: 'provider_disabled',
      reason: '绑定的渠道 alpha 已停用',
    }])
    const host = mount()
    await settle()

    const bannerEl = banner(host)
    expect(bannerEl, '停用绑定也显示提示条').not.toBeNull()
    expect(bannerEl?.querySelector('.setup-headline')?.textContent?.trim()).toBe('必需模型已停用')
    const row = bannerEl?.querySelector('[data-testid="setup-status-chat"]')
    expect(row?.textContent).toContain('绑定的渠道 alpha 已停用')
    expect(row?.textContent).toContain('暂时不能发送消息')
    expect(row?.querySelector('[data-testid="setup-action-chat"]')?.textContent)
      .toContain('去启用或改绑')

    const textarea = host.querySelector('textarea') as HTMLTextAreaElement
    textarea.value = '你好'
    textarea.dispatchEvent(new Event('input'))
    await flush()
    expect(sendButton(host).disabled, '对话模型停用时发送被禁用').toBe(true)
    expect(host.querySelector('[data-testid="chat-send-blocked"]')?.textContent)
      .toContain('绑定的渠道 alpha 已停用')
    expect(host.querySelector('[data-testid="chat-send-blocked"]')?.textContent)
      .toContain('启用或改绑')
    expect(chatPostCount()).toBe(0)
    expect(textarea.value, '草稿保留').toBe('你好')
  })

  it('配置修好后回到聊天页：ready=true 提示立即收起，发送恢复', async () => {
    state.setup = setupPayload([{ role: 'chat', required: true }])
    const host = mount()
    await settle()
    expect(banner(host)).not.toBeNull()
    expect(sendButton(host).disabled).toBe(true)

    // 去设置页修好 → 回到聊天页（组件重新挂载）
    mounted?.unmount()
    mounted = null
    document.body.innerHTML = ''
    state.setup = setupPayload([], true)
    const again = mount()
    await settle()

    expect(banner(again), 'ready=true 后提示收起').toBeNull()
    await fill(again, '配置好了')
    expect(sendButton(again).disabled).toBe(false)
  })
})

describe('缺配置期间的低频轮询', () => {
  it('ready=false 时按间隔重拉，ready=true 后停表', async () => {
    vi.useFakeTimers()
    state.setup = setupPayload([{ role: 'chat', required: true }])
    const stop = startSetupStatusWatch()
    await flush()
    expect(state.setupCalls, '订阅即拉一次').toBe(1)

    state.setup = setupPayload([], true)
    await vi.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS)
    await flush()
    expect(state.setupCalls, '一个间隔后重拉').toBe(2)

    await vi.advanceTimersByTimeAsync(SETUP_POLL_INTERVAL_MS * 3)
    await flush()
    expect(state.setupCalls, 'ready 后停止轮询').toBe(2)
    stop()
  })
})

describe('POST /chat 503 model_not_configured', () => {
  it('展示同一提示：不当网络错误、不自动重试、不重复插用户消息', async () => {
    // 初始状态未知（旧服务端也能聊），发送时服务端才暴露缺对话模型
    state.setup = setupPayload([], null)
    const host = mount()
    await settle()
    expect(banner(host)).toBeNull()

    state.setup = setupPayload([{ role: 'chat', required: true }])
    state.chatError = Object.assign(new Error('请求失败（HTTP 503）：model_not_configured'), {
      name: 'ApiError',
      kind: 'http',
      status: 503,
      body: { error: 'model_not_configured' },
    })

    await typeAndSend(host, '在吗')

    // 提示条显形（同一组件）
    expect(banner(host), '503 后显示同一条提示').not.toBeNull()
    // 不冒充网络错误
    expect(host.querySelector('.error-banner[role="alert"]'), '不显示通用错误横幅').toBeNull()
    // 不自动重试
    expect(chatPostCount(), '只发一次，不自动重试').toBe(1)
    // 不重复插用户消息
    const userBubbles = host.querySelectorAll('[data-testid="chat-message"].msg-user')
    expect(userBubbles).toHaveLength(1)
    expect(userBubbles[0].textContent).toContain('在吗')
    // 原消息就地失败说明
    expect(userBubbles[0].textContent).toContain('发送失败')
    const failed = userBubbles[0].querySelector('[data-testid="msg-retry"]') as HTMLButtonElement
    expect(failed.disabled, '缺对话模型期间重试禁用').toBe(true)
    expect(failed.getAttribute('title')).toContain('还没有配置对话模型')
  })

  it('503 带 reason 时原消息显示具体停用原因', async () => {
    state.setup = setupPayload([], null)
    const host = mount()
    await settle()
    expect(banner(host)).toBeNull()

    state.setup = setupPayload([{
      role: 'chat',
      label: '对话模型',
      required: true,
      state: 'disabled',
      code: 'model_disabled',
      reason: '模型 beta/chat 已停用',
    }])
    state.chatError = Object.assign(new Error('请求失败（HTTP 503）：model_not_configured'), {
      name: 'ApiError',
      kind: 'http',
      status: 503,
      body: { error: 'model_not_configured', reason: '模型 beta/chat 已停用' },
    })

    await typeAndSend(host, '在吗')

    expect(banner(host)).not.toBeNull()
    const userBubble = host.querySelector('[data-testid="chat-message"].msg-user')
    expect(userBubble?.textContent).toContain('发送失败')
    const retry = userBubble?.querySelector('[data-testid="msg-retry"]')
    expect(retry?.getAttribute('title')).toContain('对话模型不可用：模型 beta/chat 已停用')
    expect(chatPostCount(), '只发一次，不自动重试').toBe(1)
  })
})

describe('旧服务端兼容（ready=null / 状态接口失败）', () => {
  it('ready=null：不显示阻塞提示、不禁用聊天', async () => {
    state.setup = setupPayload([], null)
    const host = mount()
    await settle()

    expect(banner(host)).toBeNull()
    await fill(host, '旧服务端')
    expect(sendButton(host).disabled).toBe(false)

    await typeAndSend(host, '旧服务端')
    expect(chatPostCount()).toBe(1)
  })

  it('状态接口失败：不阻塞聊天，只给一行非阻塞「状态不可用」', async () => {
    installProfile()
    await ensureConnectionProfiles()
    state.setupError = Object.assign(new Error('请求失败（HTTP 404）：not found'), {
      name: 'ApiError',
      kind: 'http',
      status: 404,
    })

    const host = mount()
    await settle()

    expect(banner(host), '不显示阻塞提示').toBeNull()
    await fill(host, '照常发送')
    expect(sendButton(host).disabled).toBe(false)
    const notice = host.querySelector('[data-testid="setup-status-unavailable"]')
    expect(notice?.textContent).toContain('状态不可用')

    await typeAndSend(host, '照常发送')
    expect(chatPostCount()).toBe(1)
  })
})

describe('窄窗（940）布局约束', () => {
  it('提示条在正常文档流顶部（消息区/输入区之前），四项缺失也只占两行+摘要', async () => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 940 })
    state.setup = setupPayload([
      { role: 'chat', required: true },
      { role: 'embedding', required: true },
      { role: 'rerank', required: false, optional: true },
      { role: 'vision', required: false, optional: true },
    ])
    const host = mount()
    await settle()

    const main = host.querySelector('.chat-main') as HTMLElement
    const bannerEl = banner(host) as HTMLElement
    const inputArea = host.querySelector('.chat-input-area') as HTMLElement
    const children = [...main.children]
    expect(children.indexOf(bannerEl), '提示条是顶部的正常流元素').toBeLessThan(children.indexOf(inputArea))
    expect(inputArea.contains(bannerEl), '提示条不在输入区内叠加').toBe(false)
    // 窄窗默认收起可选项：2 行必需项 + 1 条摘要
    expect(bannerEl.querySelectorAll('.setup-row')).toHaveLength(2)
    expect(bannerEl.querySelector('[data-testid="setup-optional-summary"]')).not.toBeNull()

    // 样式契约：行内换行 + 任意断词 + 无绝对定位（窄窗不横向溢出）
    const css = readFileSync(resolve(process.cwd(), 'src/components/ModelSetupBanner.vue'), 'utf8')
    expect(css).toContain('flex-wrap: wrap')
    expect(css).toContain('overflow-wrap: anywhere')
    expect(css).toContain('min-width: 0')
    expect(css).not.toMatch(/position:\s*(absolute|fixed)/)
  })
})
