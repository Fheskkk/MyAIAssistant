import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  library,
  providers,
  providersError,
  providersLoading,
} from '../src/stores/modelAdmin'
import ModelChannelsPanel from '../src/views/settings/ModelChannelsPanel.vue'

vi.mock('../src/views/settings/ChannelPullDialog.vue', () => ({
  default: { template: '<div data-testid="channel-pull-stub"></div>' },
}))

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
  authHeaders: vi.fn(() => undefined),
  currentApiBase: vi.fn(() => '/'),
  joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
  noteUnauthorized: vi.fn(),
}))

function mountPanel(): { host: HTMLElement; app: ReturnType<typeof createApp> } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ModelChannelsPanel)
  app.mount(host)
  return { host, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

beforeEach(() => {
  providersLoading.value = false
  providersError.value = ''
  library.value = []
  providers.value = [{
    name: 'dashscope',
    base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    api_key_set: true,
    health: {
      status: 'paused',
      errors: [{
        status: 'paused',
        model: 'deepseek-v4.1-flash-1017',
        error_code: 'insufficient_quota',
        message: 'Free quota exhausted',
        next_probe_at: '2026-12-08T11:30:00+08:00',
      }],
    },
  }]
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('ModelChannelsPanel channel health', () => {
  it('渠道冷却时在渠道卡片展示可读错误与自动重试时间', async () => {
    const { host, app } = mountPanel()
    await flush()

    const alert = host.querySelector('[data-testid="channel-health-alert"]')
    expect(alert).not.toBeNull()
    expect(alert?.textContent).toContain('deepseek-v4.1-flash-1017')
    expect(alert?.textContent).toContain('额度不足')
    expect(alert?.textContent).toContain('恢复探测')

    app.unmount()
  })

  it('健康渠道不展示错误横幅', async () => {
    providers.value = [{
      name: 'dashscope',
      base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      api_key_set: true,
      health: { status: 'ok', errors: [] },
    }]
    const { host, app } = mountPanel()
    await flush()

    expect(host.querySelector('[data-testid="channel-health-alert"]')).toBeNull()

    app.unmount()
  })
})
