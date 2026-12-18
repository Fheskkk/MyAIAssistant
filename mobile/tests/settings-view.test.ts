// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 回归：GitHub 更新令牌曾只随“服务器连接”卡片的“保存”按钮落盘，
 * 只在“应用更新”里检查更新的用法每次重开设置都要重新粘贴。
 * 另外守护：测试连接显示的模型与服务器标识、检查更新后的结果提示与安装按钮。
 */

const mocks = vi.hoisted(() => ({
  updateSettings: vi.fn(async () => {}),
  settings: {
    serverBase: 'http://assistant.test:8800',
    apiToken: 'api-token',
    githubToken: '',
    lastSessionId: '',
    launchTab: 'chat',
  },
  checkLatestRelease: vi.fn(),
  downloadAndInstall: vi.fn(),
  probeConfig: vi.fn(),
  probeIdentity: vi.fn(),
}))

vi.mock('../src/stores/settings', async () => {
  const { reactive } = await import('vue')
  return {
    settings: reactive(mocks.settings),
    updateSettings: mocks.updateSettings,
    LAUNCH_TABS: [
      { key: 'chat', label: '对话' },
      { key: 'accounting', label: '记账' },
      { key: 'avatar', label: '形象' },
      { key: 'mine', label: '我的' },
    ],
  }
})

vi.mock('../src/stores/chat', () => ({ reloadAll: vi.fn(async () => {}) }))
vi.mock('../src/api/client', () => ({
  probeConfig: mocks.probeConfig,
  probeIdentity: mocks.probeIdentity,
}))
vi.mock('../src/call', () => ({
  call: { state: { value: 'idle' }, stop: vi.fn() },
}))
vi.mock('../src/appIcon', () => ({
  appIconSupported: () => false,
  applyAppIconChoice: vi.fn(),
  getAppIconChoice: vi.fn(async () => 'default'),
}))
vi.mock('../src/update', () => ({
  checkLatestRelease: mocks.checkLatestRelease,
  downloadAndInstall: mocks.downloadAndInstall,
  getAppVersion: vi.fn(async () => '0.10.0'),
}))

import SettingsView from '../src/views/SettingsView.vue'

async function flush(): Promise<void> {
  for (let i = 0; i < 8; i += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(SettingsView, { forced: false }).mount(host)
  return host
}

function githubTokenInput(host: HTMLElement): HTMLInputElement {
  const input = host.querySelector<HTMLInputElement>('input[placeholder="粘贴 GitHub 只读令牌"]')
  if (!input) throw new Error('github token input not found')
  return input
}

function button(host: HTMLElement, text: string): HTMLButtonElement {
  const found = Array.from(host.querySelectorAll('button'))
    .find((item) => item.textContent?.includes(text))
  if (!found) throw new Error(`button not found: ${text}`)
  return found
}

async function typeToken(host: HTMLElement, value: string): Promise<HTMLInputElement> {
  const input = githubTokenInput(host)
  input.value = value
  input.dispatchEvent(new Event('input'))
  await nextTick()
  return input
}

const RELEASE = {
  tag: 'release-2026.12.16',
  version: '0.10.1',
  notes: '修复语音重连',
  publishedAt: '2026-12-16T00:00:00Z',
  apkName: 'Assistant-Android-0.10.1.apk',
  apkUrl: 'https://api.github.com/repos/Fheskkk/MyAIAssistant/releases/assets/1',
  apkSize: 3314201,
}

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
  mocks.settings.githubToken = ''
  mocks.checkLatestRelease.mockResolvedValue({
    ok: true,
    release: { ...RELEASE, version: '0.10.0', apkName: 'Assistant-Android-0.10.0.apk' },
    hasUpdate: false,
    currentVersion: '0.10.0',
  })
  mocks.probeConfig.mockResolvedValue({
    roles: { chat: 'openai/gpt-4o' },
    provider: 'openai',
    model: 'gpt-4o',
    source: 'file',
    providers: ['openai'],
  })
  mocks.probeIdentity.mockResolvedValue({ server_id: '3f2b8c1e-5d4a-4e6f-9a7b-0c1d2e3f4a5b' })
})

describe('SettingsView GitHub 更新令牌持久化', () => {
  it('打开设置页时回填已保存的令牌', async () => {
    mocks.settings.githubToken = 'ghp_saved'
    const host = mount()
    await flush()

    expect(githubTokenInput(host).value).toBe('ghp_saved')
  })

  it('令牌失焦后自动保存，不依赖服务器连接卡的保存按钮', async () => {
    const host = mount()
    await flush()

    const input = await typeToken(host, '  ghp_new_token  ')
    input.dispatchEvent(new Event('change'))
    await flush()

    expect(mocks.updateSettings).toHaveBeenCalledWith({ githubToken: 'ghp_new_token' })
  })

  it('点击检查更新前先持久化令牌再请求 GitHub', async () => {
    const host = mount()
    await flush()

    await typeToken(host, 'ghp_check')
    button(host, '检查更新').click()
    await flush()

    expect(mocks.updateSettings).toHaveBeenCalledWith({ githubToken: 'ghp_check' })
    expect(mocks.checkLatestRelease).toHaveBeenCalledWith('ghp_check')
  })
})

function connectionProbe(host: HTMLElement): HTMLElement | null {
  return host.querySelector<HTMLElement>('.probe.ok, .probe.fail')
}

function hasButton(host: HTMLElement, text: string): boolean {
  return Array.from(host.querySelectorAll('button')).some((item) => item.textContent?.includes(text))
}

describe('SettingsView 测试连接', () => {
  it('连接成功时显示聊天角色绑定的模型与服务器标识前 8 位', async () => {
    const host = mount()
    await flush()

    button(host, '测试连接').click()
    await flush()

    expect(host.querySelector('.probe.fail')).toBeNull()
    expect(connectionProbe(host)?.textContent).toBe('连接成功 · 模型 openai/gpt-4o · 服务器 3f2b8c1e…')
  })

  it('聊天角色还没有绑定模型时显示“未绑定”', async () => {
    mocks.probeConfig.mockResolvedValue({
      roles: { chat: null }, provider: null, model: null, source: 'file', providers: [],
    })
    const host = mount()
    await flush()

    button(host, '测试连接').click()
    await flush()

    expect(connectionProbe(host)?.textContent).toContain('模型 未绑定')
  })

  it('服务器标识接口取不到时整次连接测试按失败显示，不提示连接成功', async () => {
    mocks.probeIdentity.mockRejectedValue(new Error('请求失败（HTTP 503）：identity_unavailable'))
    const host = mount()
    await flush()

    button(host, '测试连接').click()
    await flush()

    expect(host.querySelector('.probe.ok')).toBeNull()
    expect(host.querySelector('.probe.fail')?.textContent).toBe('请求失败（HTTP 503）：identity_unavailable')
  })
})

describe('SettingsView 检查更新', () => {
  it('有新版本时提示版本号并出现“下载并安装”按钮', async () => {
    mocks.checkLatestRelease.mockResolvedValue({
      ok: true, release: RELEASE, hasUpdate: true, currentVersion: '0.10.0',
    })
    const host = mount()
    await flush()

    button(host, '检查更新').click()
    await flush()

    expect(host.textContent).toContain('发现新版本 v0.10.1')
    expect(host.textContent).toContain('修复语音重连')
    expect(hasButton(host, '下载并安装')).toBe(true)
  })

  it('已是最新版本时只提示已是最新，不出现“下载并安装”按钮', async () => {
    const host = mount()
    await flush()

    button(host, '检查更新').click()
    await flush()

    expect(host.textContent).toContain('当前已是最新版本')
    expect(hasButton(host, '下载并安装')).toBe(false)
  })
})

describe('SettingsView 冷启动首页', () => {
  it('提供四页签选择，切换后写入本机设置并说明只影响冷启动', async () => {
    mocks.updateSettings.mockClear()
    const host = mount()
    await flush()

    const select = host.querySelector<HTMLSelectElement>(
      '[data-testid="launch-tab-settings"] select',
    )
    expect(select).not.toBeNull()
    expect(select?.options.length).toBe(4)
    select!.value = 'accounting'
    select!.dispatchEvent(new Event('change'))
    await flush()

    expect(mocks.updateSettings).toHaveBeenCalledWith({ launchTab: 'accounting' })
    expect(host.textContent).toContain('下次冷启动')
    expect(host.textContent).toContain('从后台切回会保持当前页')
  })
})
