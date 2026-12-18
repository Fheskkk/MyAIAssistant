import { createApp, h } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return { ...actual, apiRequest: vi.fn() }
})

import { apiRequest } from '../src/api/client'
import BackgroundTaskPanel from '../src/components/BackgroundTaskPanel.vue'

const mockedRequest = vi.mocked(apiRequest)

function mountPanel(sessionId = 'ses_bg') {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp({
    render: () => h(BackgroundTaskPanel, { sessionId }),
  })
  app.mount(host)
  return { host, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
}

function task(id: string, state: string, extra: Record<string, unknown> = {}) {
  return {
    task_id: id,
    session_id: 'ses_bg',
    title: `任务 ${id}`,
    state,
    progress: state === 'running' ? '正在处理' : '',
    error: null,
    created_at: '2026-11-24T10:00:00+08:00',
    updated_at: '2026-11-24T10:00:00+08:00',
    ...extra,
  }
}

beforeEach(() => {
  mockedRequest.mockReset()
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('BackgroundTaskPanel', () => {
  it('展示全部任务状态与真实进度，且不暴露内部执行体名称', async () => {
    mockedRequest.mockResolvedValueOnce({
      tasks: [
        task('tsk_queued', 'queued', { progress: '排队中' }),
        task('tsk_running', 'running', { progress: '正在处理 2/5' }),
        task('tsk_waiting', 'waiting_for_input', { progress: '等待补充资料' }),
        task('tsk_ok', 'succeeded', { progress: '已完成', delivery_state: 'delivered' }),
        task('tsk_bad', 'failed', { error: '运行中断，请重试', delivery_state: 'pending' }),
        task('tsk_stop', 'cancelled', { progress: '已取消', delivery_state: 'suppressed' }),
      ],
    })

    const { host } = mountPanel()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith(
      'GET',
      'tasks?session_id=ses_bg',
    )
    const text = host.textContent ?? ''
    for (const label of ['排队中', '执行中', '等待输入', '已完成', '失败', '已取消']) {
      expect(text).toContain(label)
    }
    expect(text).toContain('正在处理 2/5')
    expect(text).toContain('接力中')
    expect(text).toContain('已交付')
    expect(text).toContain('待对话处理')
    expect(text).toContain('已忽略')
    expect(host.querySelectorAll('[data-testid="task-item"]')).toHaveLength(6)

    for (const internal of ['worker', '子 Agent', 'AgentRunner', 'executor', '子Agent']) {
      expect(text.toLowerCase()).not.toContain(internal.toLowerCase())
    }
  })

  it('取消请求被接受后才显示取消结果，期间只显示取消中', async () => {
    let resolveCancel: (value: unknown) => void = () => undefined
    mockedRequest
      .mockResolvedValueOnce({ tasks: [task('tsk_running', 'running')] })
      .mockImplementationOnce(
        () => new Promise((resolve) => {
          resolveCancel = resolve
        }),
      )
      .mockResolvedValueOnce({ tasks: [task('tsk_running', 'cancelled')] })

    const { host } = mountPanel()
    await flush()

    const button = host.querySelector('[data-testid="task-cancel"]') as HTMLButtonElement
    expect(button).toBeTruthy()
    expect(button.disabled).toBe(false)
    expect(host.textContent).not.toContain('已取消')

    button.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith(
      'POST',
      'tasks/tsk_running/cancel',
    )
    // POST 未返回前不得声称已取消
    expect(host.textContent).toContain('取消中')
    expect(host.textContent).not.toContain('已取消')

    resolveCancel({ task_id: 'tsk_running', state: 'accepted' })
    await flush()

    expect(host.textContent).toContain('已取消')
    expect(host.querySelector('[data-testid="task-cancel"]')).toBeNull()
  })

  it('刷新按钮重新查询任务，空列表显示真实空态', async () => {
    mockedRequest
      .mockResolvedValueOnce({ tasks: [] })
      .mockResolvedValueOnce({ tasks: [task('tsk_new', 'queued')] })

    const { host } = mountPanel()
    await flush()

    expect(host.textContent).toContain('暂无接力任务')
    const refresh = host.querySelector('[data-testid="task-refresh"]') as HTMLButtonElement
    refresh.click()
    await flush()

    expect(host.querySelectorAll('[data-testid="task-item"]')).toHaveLength(1)
    expect(host.textContent).toContain('排队中')
  })
})
