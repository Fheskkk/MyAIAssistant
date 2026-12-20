/**
 * 设置 → 常规 → 关于与更新：公开 Release 匿名更新。
 * 覆盖：页面不再出现 GitHub 更新令牌输入；无令牌也能检查更新并展示可用版本。
 * 使用真实 store + mock Tauri 全局桥；不发真实请求。
 */
import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import SettingsGeneralPage from '../src/views/settings/SettingsGeneralPage.vue'
import { disposeUpdater, initUpdater, updater } from '../src/stores/updater'

const invokeMock = vi.fn(async (command: string) => {
  if (command === 'updater_info') return { current_version: '0.10.0' }
  if (command === 'updater_get_status') {
    return {
      phase: 'idle',
      manual: false,
      version: null,
      notes: null,
      error: null,
      downloaded: null,
      total: null,
    }
  }
  if (command === 'updater_check') {
    return {
      phase: 'available',
      manual: true,
      version: '0.11.0',
      notes: '匿名更新',
      error: null,
      downloaded: null,
      total: null,
    }
  }
  throw new Error(`unexpected command ${command}`)
})

async function flush(count = 16): Promise<void> {
  for (let index = 0; index < count; index += 1) await Promise.resolve()
}

beforeEach(() => {
  invokeMock.mockClear()
  ;(window as unknown as { __TAURI__?: unknown }).__TAURI__ = {
    core: { invoke: invokeMock },
    event: { listen: async () => () => {} },
  }
})

afterEach(() => {
  disposeUpdater()
  updater.available = false
  delete (window as unknown as { __TAURI__?: unknown }).__TAURI__
  document.body.innerHTML = ''
})

describe('设置页关于与更新（无 GitHub 令牌）', () => {
  it('不再渲染更新令牌输入，也不出现令牌文案', async () => {
    await initUpdater()
    const host = document.createElement('div')
    document.body.appendChild(host)
    createApp(SettingsGeneralPage).mount(host)
    await flush()

    expect(host.querySelector('[data-testid="updater-token"]')).toBeNull()
    expect(host.querySelector('[data-testid="updater-token-save"]')).toBeNull()
    expect(host.textContent).not.toContain('更新访问令牌')
    expect(host.textContent).not.toContain('保存令牌')
  })

  it('无令牌也能检查更新并展示可用版本', async () => {
    await initUpdater()
    const host = document.createElement('div')
    document.body.appendChild(host)
    createApp(SettingsGeneralPage).mount(host)
    await flush()

    const check = host.querySelector<HTMLButtonElement>('[data-testid="updater-check"]')
    expect(check).not.toBeNull()
    check!.click()
    await flush()

    expect(invokeMock).toHaveBeenCalledWith('updater_check')
    expect(host.querySelector('[data-testid="updater-status"]')?.textContent)
      .toContain('发现新版本 v0.11.0')
    expect(host.querySelector('[data-testid="updater-install"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="updater-install"]')?.textContent)
      .toContain('立即更新到 v0.11.0')

    const commands = invokeMock.mock.calls.map(([command]) => command)
    expect(commands).not.toContain('updater_set_token')
    expect(commands).not.toContain('updater_clear_token')
  })
})
