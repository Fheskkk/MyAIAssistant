// @vitest-environment jsdom

import { createApp, h, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const state = await vi.hoisted(async () => {
  const { reactive, ref } = await import('vue')
  return {
    call: {
      state: ref('idle'),
      error: ref(''),
      interrupted: ref(false),
      start: vi.fn(async () => {}),
      stop: vi.fn(),
      interrupt: vi.fn(),
    },
    chat: reactive({ running: false, streaming: false, pendingIncomplete: false }),
    brand: reactive({ ai_name: '阿零' }),
    avatars: reactive({ ai: 'blob:avatar' }),
  }
})

vi.mock('../src/call', () => ({ call: state.call }))
vi.mock('../src/stores/chat', () => ({ chat: state.chat }))
vi.mock('../src/stores/brand', () => ({ brand: state.brand, avatars: state.avatars }))

import AvatarView from '../src/views/AvatarView.vue'

async function flush(): Promise<void> {
  for (let i = 0; i < 6; i += 1) await Promise.resolve()
  await nextTick()
}

function mount(): {
  host: HTMLElement
  unmount: () => void
  goChat: ReturnType<typeof vi.fn>
  openSettings: ReturnType<typeof vi.fn>
} {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const goChat = vi.fn()
  const openSettings = vi.fn()
  const app = createApp({
    render: () => h(AvatarView as never, {
      onGoChat: goChat,
      onOpenSettings: openSettings,
    }),
  })
  app.mount(host)
  return { host, unmount: () => app.unmount(), goChat, openSettings }
}

function text(host: HTMLElement, testId: string): string {
  return host.querySelector(`[data-testid="${testId}"]`)?.textContent?.trim() ?? ''
}

beforeEach(() => {
  document.body.innerHTML = ''
  state.call.state.value = 'idle'
  state.call.error.value = ''
  state.call.interrupted.value = false
  state.chat.running = false
  state.chat.streaming = false
  state.chat.pendingIncomplete = false
  state.avatars.ai = 'blob:avatar'
  state.call.start.mockClear()
  state.call.stop.mockClear()
  state.call.start.mockImplementation(async () => {
    state.call.state.value = 'listening'
  })
})

describe('AvatarView', () => {
  it('shows idle and starts a call from the round button', async () => {
    const { host, unmount, goChat } = mount()
    await flush()
    expect(text(host, 'avatar-state')).toBe('待机')
    const button = host.querySelector('[data-testid="avatar-call"]') as HTMLButtonElement
    expect(button.getAttribute('aria-label')).toBe('开始语音通话')
    button.click()
    await flush()
    expect(state.call.start).toHaveBeenCalledTimes(1)
    // 启动成功后自动切回对话页
    state.call.state.value = 'listening'
    await flush()
    expect(goChat).toHaveBeenCalledTimes(1)
    unmount()
  })

  it('在形象页点圆形按钮直接挂断通话，不切页签', async () => {
    state.call.state.value = 'speaking'
    const { host, unmount, goChat } = mount()
    await flush()
    expect(text(host, 'avatar-state')).toBe('说话中')
    const button = host.querySelector('[data-testid="avatar-call"]') as HTMLButtonElement
    expect(button.getAttribute('aria-label')).toBe('挂断通话')
    expect(host.querySelector('.avatar-call-label')?.textContent).toBe('挂断')
    expect(button.classList.contains('active')).toBe(true)
    button.click()
    await flush()
    expect(state.call.stop).toHaveBeenCalledTimes(1)
    expect(goChat).not.toHaveBeenCalled()
    unmount()
  })

  it('shows interrupted after a barge-in', async () => {
    state.call.state.value = 'listening'
    state.call.interrupted.value = true
    const { host, unmount } = mount()
    await flush()
    expect(text(host, 'avatar-state')).toBe('被打断')
    unmount()
  })

  it('shows failure with retry and voice-service check', async () => {
    state.call.error.value = '麦克风重新启动失败，通话已结束'
    const { host, unmount, openSettings } = mount()
    await flush()
    expect(text(host, 'avatar-state')).toBe('连接失败')
    expect(text(host, 'avatar-error')).toContain('麦克风重新启动失败')
    const check = host.querySelector('[data-testid="avatar-check-service"]') as HTMLButtonElement
    check.click()
    expect(openSettings).toHaveBeenCalledTimes(1)
    const retry = host.querySelector('[data-testid="avatar-retry"]') as HTMLButtonElement
    retry.click()
    await flush()
    expect(state.call.start).toHaveBeenCalledTimes(1)
    unmount()
  })

  it('falls back to the name initial when the avatar image fails', async () => {
    const { host, unmount } = mount()
    await flush()
    const image = host.querySelector('.avatar-orb img') as HTMLImageElement
    expect(image).toBeTruthy()
    image.dispatchEvent(new Event('error'))
    await flush()
    expect(host.querySelector('.avatar-orb img')).toBeNull()
    expect(host.querySelector('.avatar-letter')?.textContent).toBe('阿')
    unmount()
  })
})
