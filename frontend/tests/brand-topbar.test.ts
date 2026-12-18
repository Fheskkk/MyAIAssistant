import { createApp, type Component } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('vue-router', () => ({
  useRoute: () => ({ name: 'chat' }),
  RouterLink: { template: '<a><slot /></a>' },
}))
vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(async () => ({})),
  currentApiBase: () => 'http://backend.test',
  joinUrl: (base: string, path: string) => `${base}/${path.replace(/^\/+/, '')}`,
  authHeaders: () => undefined,
  noteUnauthorized: () => false,
}))

import AppTopbar from '../src/components/AppTopbar.vue'
import DesktopTitlebar from '../src/components/DesktopTitlebar.vue'
import { avatars, brand } from '../src/stores/brand'

let mounted: ReturnType<typeof createApp> | null = null

function mount(component: Component): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(component)
  mounted.mount(host)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
}

beforeEach(() => {
  brand.value = { ai_name: '小助手', user_name: '测试用户', app_title: '小助手' }
  avatars.value = { ai: 'http://backend.test/assistant.png', user: null }
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
})

describe('左上角 AI 身份', () => {
  it('头像缺席时回退桃子图标，不渲染破损图片', async () => {
    avatars.value = { ai: null, user: null }
    const host = mount(AppTopbar)
    await flush()

    expect(host.querySelector('img.brand-avatar')).toBeNull()
    expect(host.querySelector('.peach')?.textContent).toBe('🍑')
  })
})
