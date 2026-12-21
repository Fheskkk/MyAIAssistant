import { createApp, h, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 聊天输入框上方的知识库下拉：
 * 1. 默认项文案是「不限定（AI 自己找）」（不再是「全部知识库」）；
 * 2. 只列已授权 AI 访问的库（既有授权过滤不变）；
 * 3. 选中某个库时，下拉下方显示该库说明一行；未选/没有说明时不显示；
 *    「不限定」时不显示任何库说明。
 *
 * 只打桩 WS/语音/路由等重依赖，数据面用真实 apiRequest 替身驱动。
 */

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

vi.mock('../src/ws/stream', () => ({
  StreamConnection: class {
    session: string
    constructor(session: string) {
      this.session = session
    }
    connect(): void {}
    dispose(): void {}
    sendText(): void {}
  },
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

const LIBRARIES = [
  {
    library_id: 'default',
    name: '默认知识库',
    description: '日常资料与随手记',
    ai_access: true,
  },
  {
    library_id: 'notes',
    name: '读书笔记',
    description: '读书摘录与批注，按书名归档',
    ai_access: true,
  },
  // 未授权：不应出现在下拉里
  { library_id: 'secret', name: '私密资料', description: '不该被 AI 读', ai_access: false },
  // 已授权但没有说明：选中时不显示说明行
  { library_id: 'blank', name: '无说明库', ai_access: true },
]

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
  for (let index = 0; index < 12; index += 1) await Promise.resolve()
  await nextTick()
}

function select(host: HTMLElement): HTMLSelectElement {
  const element = host.querySelector('[data-testid="chat-library-select"]') as HTMLSelectElement | null
  expect(element).not.toBeNull()
  return element as HTMLSelectElement
}

function description(host: HTMLElement): HTMLElement | null {
  return host.querySelector('[data-testid="chat-library-desc"]')
}

async function choose(host: HTMLElement, value: string): Promise<void> {
  const element = select(host)
  element.value = value
  element.dispatchEvent(new Event('change'))
  await flush()
}

beforeEach(() => {
  mocks.apiRequest.mockReset()
  routeState.query = {}
  mocks.apiRequest.mockImplementation(async (_method: string, path: string) => {
    if (path.startsWith('history?')) return EMPTY_HISTORY
    if (path === 'knowledge/libraries') return { libraries: LIBRARIES }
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

describe('聊天知识库下拉', () => {
  it('默认项是「不限定（AI 自己找）」，不再写「全部知识库」', async () => {
    const host = mount()
    await flush()

    const options = [...select(host).options].map((item) => item.textContent?.trim())
    expect(options[0]).toBe('不限定（AI 自己找）')
    expect(options).not.toContain('全部知识库')
    expect(select(host).value).toBe('')
  })

  it('只列已授权 AI 访问的库，未授权的库不出现', async () => {
    const host = mount()
    await flush()

    const labels = [...select(host).options].map((item) => item.textContent?.trim())
    expect(labels).toContain('默认知识库')
    expect(labels).toContain('读书笔记')
    expect(labels).not.toContain('私密资料')
  })

  it('选中某个库时在下拉下方显示它的一句说明；切回不限定即隐藏', async () => {
    const host = mount()
    await flush()

    expect(description(host)).toBeNull()

    await choose(host, 'notes')
    const line = description(host)
    expect(line).not.toBeNull()
    expect(line?.textContent?.trim()).toBe('读书摘录与批注，按书名归档')
    // 完整说明放 title，界面上单行截断
    expect(line?.getAttribute('title')).toBe('读书摘录与批注，按书名归档')

    await choose(host, '')
    expect(description(host)).toBeNull()
  })

  it('选中的库没有说明时不显示说明行', async () => {
    const host = mount()
    await flush()

    await choose(host, 'blank')
    expect(description(host)).toBeNull()
  })
})
