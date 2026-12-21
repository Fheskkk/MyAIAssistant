import { createApp, h } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'

import RunStopButton from '../src/components/RunStopButton.vue'
import { useRunControl } from '../src/composables/useRunControl'
import { parseStreamFrame } from '../src/ws/stream'

function mountButton(initialPhase: string) {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp({
    render: () => h(RunStopButton, { phase: initialPhase }),
  })
  app.mount(host)
  return { host, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 4; index += 1) await Promise.resolve()
}

afterEach(() => {
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('RunStopButton', () => {
  it('运行中显示停止按钮，停止中禁用且不提前声称已停止', async () => {
    const { host, app } = mountButton('running')
    const button = host.querySelector('[data-testid="chat-stop"]') as HTMLButtonElement
    expect(button).toBeTruthy()
    expect(button.disabled).toBe(false)
    expect(host.textContent).not.toContain('已停止')

    button.click()
    // 父级仅把 phase 切到 stopping；未收到 run_state 前不得出现「已停止」
    app.unmount()
    document.body.innerHTML = ''
    const stopping = mountButton('stopping')
    const disabled = stopping.host.querySelector('[data-testid="chat-stop"]') as HTMLButtonElement
    expect(disabled.disabled).toBe(true)
    expect(stopping.host.textContent).toContain('停止中')
    expect(stopping.host.textContent).not.toContain('已停止')
  })

  it('只有 cancelled 终态才显示已停止', () => {
    const { host } = mountButton('cancelled')
    expect(host.querySelector('[data-testid="chat-stop"]')).toBeNull()
    expect(host.textContent).toContain('已停止')
    expect(host.querySelector('[data-testid="run-stopped"]')).toBeTruthy()
  })
})

describe('useRunControl', () => {
  it('HTTP accepted 后仍处于 stopping，直到 run_state cancelled 才终态', async () => {
    let resolveStop: (value?: unknown) => void = () => undefined
    const requestStop = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveStop = resolve
        }),
    )
    const control = useRunControl(requestStop as never)
    control.begin('evt_turn')
    const pending = control.stop()

    expect(control.phase.value).toBe('stopping')
    expect(requestStop).toHaveBeenCalledWith({ turn_ref: 'evt_turn' })
    expect(control.phase.value).not.toBe('cancelled')

    resolveStop({ status: 'accepted' })
    await pending
    expect(control.phase.value).toBe('stopping')

    control.finish('cancelled')
    expect(control.phase.value).toBe('cancelled')
  })

  it('run_state 早于 POST 响应到达时不会被 begin 覆盖回运行中', () => {
    const control = useRunControl(vi.fn() as never)
    control.finish('cancelled', 'evt_fast')
    control.begin('evt_fast')
    expect(control.phase.value).toBe('cancelled')
  })

  it('停止请求失败时回到 running，不显示已停止', async () => {
    const control = useRunControl(vi.fn().mockRejectedValue(new Error('network')) as never)
    control.begin('evt_turn')
    await control.stop()
    expect(control.phase.value).toBe('running')
    expect(control.stopError.value).toBe('network')

    const idle = useRunControl(vi.fn() as never)
    idle.begin('')
    expect(await idle.stop()).toBe(false)
  })
})

describe('run_state WS frame', () => {
  it('识别当前后端的 done 收尾帧', () => {
    expect(parseStreamFrame('{"type":"done"}')).toEqual({ done: true })
  })

  it('认领为非收尾元数据帧，不触发 done', () => {
    const frame = parseStreamFrame(
      JSON.stringify({
        type: 'run_state',
        session_id: 'ses_1',
        turn_ref: 'evt_1',
        state: 'cancelled',
      }),
    )
    expect(frame.done).toBeUndefined()
    expect(frame.runState).toEqual({
      sessionId: 'ses_1',
      turnRef: 'evt_1',
      state: 'cancelled',
    })
  })
})
