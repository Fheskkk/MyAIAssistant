import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('vue-router', () => ({
  RouterLink: { template: '<a><slot /></a>' },
}))

import AppSidebar from '../src/components/AppSidebar.vue'
import { connectionState, type ConnectionState } from '../src/stores/connection'

let mounted: ReturnType<typeof createApp> | null = null

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(AppSidebar, { active: 'chat' })
  mounted.mount(host)
  return host
}

function statusDot(host: HTMLElement): HTMLElement {
  const dot = host.querySelector<HTMLElement>('[data-testid="backend-status"] .status-dot')
  if (!dot) throw new Error('backend status dot not found')
  return dot
}

beforeEach(() => {
  connectionState.value = 'configured'
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  connectionState.value = 'unconfigured'
})

describe('侧边栏后端状态', () => {
  it('圆点按状态变色/闪烁，悬停标签与读屏标签一致', async () => {
    const cases: Array<[ConnectionState, string[], string]> = [
      ['unconfigured', ['unknown'], '未配置 · 请先在设置中添加后端'],
      ['configured', ['pending'], '待连接 · 尚未检测后端'],
      ['checking', ['pending', 'blink'], '检测中 · 正在连接后端'],
      ['connected', ['online'], '已连接 · 后端正常'],
      ['auth-failed', ['auth'], '认证失败 · 请检查访问令牌'],
      ['unreachable', ['offline', 'blink'], '断开 · 待后端连接'],
    ]
    const host = mount()

    for (const [state, classes, label] of cases) {
      connectionState.value = state
      await nextTick()
      const dot = statusDot(host)
      for (const className of classes) {
        expect(dot.classList.contains(className)).toBe(true)
      }
      expect(dot.classList.contains('blink')).toBe(classes.includes('blink'))
      expect(dot.getAttribute('aria-label')).toBe(label)
      const tip = host.querySelector('[data-testid="backend-status"] .side-status-tip')
      expect(tip?.getAttribute('role')).toBe('tooltip')
      expect(tip?.textContent).toBe(label)
    }
  })
})
