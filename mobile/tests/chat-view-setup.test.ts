// @vitest-environment jsdom

/**
 * 对话页「模型未配置」只读提示的渲染与发送禁用。
 * 直接摆 setup store 的状态，断言渲染结果；状态解析由 setup-status.test.ts 守护。
 */
import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/stores/settings', async () => {
  const { reactive } = await import('vue')
  return {
    settings: reactive({ serverBase: '', apiToken: '', githubToken: '', lastSessionId: '' }),
    updateSettings: vi.fn(async () => {}),
  }
})
vi.mock('../src/stores/brand', async () => {
  const { reactive } = await import('vue')
  return {
    loadBrand: vi.fn(),
    avatars: reactive({ ai: '', user: '' }),
    brand: reactive({ ai_name: 'AI', user_name: '我' }),
  }
})
vi.mock('../src/call', () => ({
  call: {
    state: { value: 'idle' },
    error: { value: '' },
    userText: { value: '' },
    assistantText: { value: '' },
    start: vi.fn(),
    stop: vi.fn(),
    interrupt: vi.fn(),
  },
}))
vi.mock('@capacitor/app', () => ({
  App: { addListener: vi.fn(async () => ({ remove: vi.fn() })) },
}))

import ChatView from '../src/views/ChatView.vue'
import { chat } from '../src/stores/chat'
import { resetSetup, setup } from '../src/stores/setup'

async function flush(): Promise<void> {
  for (let i = 0; i < 8; i += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(ChatView).mount(host)
  return host
}

function setDraft(host: HTMLElement, text: string): void {
  const input = host.querySelector('.composer .input') as HTMLTextAreaElement
  input.value = text
  input.dispatchEvent(new Event('input'))
}

beforeEach(() => {
  document.body.innerHTML = ''
  resetSetup()
  Object.assign(chat, {
    currentSid: 's1',
    status: 'open',
    timeline: [],
    outbox: [],
    streaming: false,
    streamingText: '',
    pendingIncomplete: false,
    running: false,
    runTurnRef: '',
    banner: '',
    authError: false,
    confirmCard: null,
  })
})

describe('对话页「模型未配置」只读提示', () => {
  it('缺对话模型：顶部醒目提示写清原因，禁用发送但保留草稿', async () => {
    Object.assign(setup, {
      status: 'missing',
      ready: false,
      requiredMissing: ['chat'],
      missing: [{
        role: 'chat',
        label: '对话模型',
        required: true,
        optional: false,
        state: 'missing',
        code: 'not_configured',
        reason: '',
        provider: '',
        model: '',
        fix: '',
      }],
    })

    const host = mount()
    await flush()
    setDraft(host, '这条先别丢')
    await flush()

    const banner = host.querySelector('[data-testid="setup-banner"]') as HTMLElement
    expect(banner, '顶部应出现只读提示').not.toBeNull()
    expect(banner.textContent).toContain('服务端还缺对话模型，请在电脑端配置')
    expect(banner.textContent).toContain('暂时无法发送消息')
    // 安卓没有模型配置入口：不提供设置跳转按钮
    expect(banner.querySelector('button')).toBeNull()

    const send = host.querySelector('.send-btn') as HTMLButtonElement
    expect(send.disabled).toBe(true)
    const input = host.querySelector('.composer .input') as HTMLTextAreaElement
    expect(input.value).toBe('这条先别丢')
    expect(input.getAttribute('placeholder')).toContain('暂时无法发送')

    // 回车也不发送、不清空草稿
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    await flush()
    expect(input.value).toBe('这条先别丢')
    expect(chat.outbox).toEqual([])
  })

  it('缺对话 + 向量两个模型：只显示无法发送，不出现“聊天仍可正常使用”', async () => {
    const item = (role: string, label: string) => ({
      role,
      label,
      required: true,
      optional: false,
      state: 'missing',
      code: 'not_configured',
      reason: '',
      provider: '',
      model: '',
      fix: '',
    })
    Object.assign(setup, {
      status: 'missing',
      ready: false,
      requiredMissing: ['chat', 'embedding'],
      missing: [item('chat', '对话模型'), item('embedding', '向量模型')],
    })

    const host = mount()
    await flush()

    const banner = host.querySelector('[data-testid="setup-banner"]') as HTMLElement
    expect(banner.textContent).toContain('服务端还缺对话模型和向量模型，请在电脑端配置')
    expect(banner.textContent).toContain('暂时无法发送消息')
    expect(banner.textContent).not.toContain('聊天仍可正常使用')
    expect(banner.textContent).not.toContain('记忆/知识库暂不可用')
    expect((host.querySelector('.send-btn') as HTMLButtonElement).disabled).toBe(true)
  })

  it('只缺向量模型：聊天可发送，提示记忆/知识库暂不可用', async () => {
    Object.assign(setup, {
      status: 'missing',
      ready: false,
      requiredMissing: ['embedding'],
      missing: [{
        role: 'embedding',
        label: '向量模型',
        required: true,
        optional: false,
        state: 'missing',
        code: 'not_configured',
        reason: '',
        provider: '',
        model: '',
        fix: '',
      }],
    })

    const host = mount()
    await flush()
    setDraft(host, '还能聊')
    await flush()

    const banner = host.querySelector('[data-testid="setup-banner"]') as HTMLElement
    expect(banner.textContent).toContain('服务端还缺向量模型，请在电脑端配置')
    expect(banner.textContent).toContain('记忆/知识库暂不可用')
    expect(banner.textContent).not.toContain('暂时无法发送消息')
    const send = host.querySelector('.send-btn') as HTMLButtonElement
    expect(send.disabled).toBe(false)
  })

  it('配置齐全（ready=true）：不显示阻塞提示', async () => {
    Object.assign(setup, {
      status: 'ready',
      ready: true,
      requiredMissing: [],
      missing: [],
    })

    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="setup-banner"]')).toBeNull()
    setDraft(host, '正常发送')
    await flush()
    expect((host.querySelector('.send-btn') as HTMLButtonElement).disabled).toBe(false)
  })

  it('状态不可用（ready=null/旧服务端）：静默不提示，聊天照常可发', async () => {
    Object.assign(setup, {
      status: 'unavailable',
      ready: null,
      requiredMissing: [],
      missing: [],
    })

    const host = mount()
    await flush()
    setDraft(host, '旧服务端也能发')
    await flush()

    expect(host.querySelector('[data-testid="setup-banner"]')).toBeNull()
    expect((host.querySelector('.send-btn') as HTMLButtonElement).disabled).toBe(false)
  })

  it('首次启动四项缺项：必需项醒目，可选收成一条摘要且默认折叠', async () => {
    const item = (role: string, label: string, optional = false) => ({
      role,
      label,
      required: !optional,
      optional,
      state: 'missing',
      code: 'not_configured',
      reason: '',
      provider: '',
      model: '',
      fix: '',
    })
    Object.assign(setup, {
      status: 'missing',
      ready: false,
      requiredMissing: ['chat', 'embedding'],
      missing: [
        item('chat', '对话模型'),
        item('embedding', '向量模型'),
        item('rerank', '重排', true),
        item('vision', '识图', true),
      ],
    })

    const host = mount()
    await flush()

    const banner = host.querySelector('[data-testid="setup-banner"]') as HTMLElement
    expect(banner.textContent).toContain('服务端还缺对话模型和向量模型，请在电脑端配置')
    expect(banner.textContent).toContain('暂时无法发送消息')
    expect(banner.textContent).not.toContain('聊天仍可正常使用')

    const toggle = banner.querySelector('[data-testid="setup-optional-toggle"]') as HTMLButtonElement
    expect(toggle.textContent).toContain('另有 2 项可选能力未配置（重排、识图）')
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    // 默认折叠：可选项不铺开成两行
    expect(banner.querySelector('[data-testid="setup-optional"]')).toBeNull()
    expect(banner.textContent).not.toContain('重排未配置')

    toggle.click()
    await flush()
    const list = banner.querySelector('[data-testid="setup-optional"]') as HTMLElement
    expect(list.textContent).toContain('重排未配置（可选，不影响使用）')
    expect(list.textContent).toContain('识图未配置（可选，不影响使用）')
    expect(toggle.getAttribute('aria-expanded')).toBe('true')

    // 点击展开不改变发送语义
    expect((host.querySelector('.send-btn') as HTMLButtonElement).disabled).toBe(true)
  })

  it('只缺可选项：一条摘要，不阻塞发送', async () => {
    Object.assign(setup, {
      status: 'missing',
      ready: false,
      requiredMissing: [],
      missing: [{
        role: 'voice',
        label: '语音模型',
        required: false,
        optional: true,
        state: 'missing',
        code: 'not_configured',
        reason: '',
        provider: '',
        model: '',
        fix: '',
      }],
    })

    const host = mount()
    await flush()
    setDraft(host, '可选缺项不影响')
    await flush()

    const banner = host.querySelector('[data-testid="setup-banner"]') as HTMLElement
    expect(banner.textContent).toContain('另有 1 项可选能力未配置（语音模型）')
    expect(banner.querySelector('[data-testid="setup-optional"]')).toBeNull()
    expect((host.querySelector('.send-btn') as HTMLButtonElement).disabled).toBe(false)
  })
})
